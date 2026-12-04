"""Tiny cached C11 accelerator for Cap'n Proto log scanning, CAN extraction, scalar fields, and DBC decode.

Compiles once into ~/.cache/logreader_mcp/native/ with `cc -O3` and loads via ctypes
(releasing the GIL so ThreadPoolExecutor scales across cores without fork/IPC overhead).
All Cap'n Proto struct offsets and defaults are queried from the live schema at runtime.
"""
from __future__ import annotations

import ctypes
import hashlib
import os
import shutil
import struct
import subprocess
import threading
from pathlib import Path

import numpy as np

_C_SRC = r"""
#include <stdint.h>
#include <stddef.h>
#include <string.h>

static inline uint32_t rd_u32(const uint8_t *p) { uint32_t v; memcpy(&v, p, 4); return v; }
static inline uint64_t rd_u64(const uint8_t *p) { uint64_t v; memcpy(&v, p, 8); return v; }
static inline uint16_t rd_u16(const uint8_t *p) { uint16_t v; memcpy(&v, p, 2); return v; }
static inline int32_t  rd_i32(const uint8_t *p) { int32_t  v; memcpy(&v, p, 4); return v; }
static inline int64_t  rd_i64(const uint8_t *p) { int64_t  v; memcpy(&v, p, 8); return v; }
static inline float    rd_f32(const uint8_t *p) { float    v; memcpy(&v, p, 4); return v; }
static inline double   rd_f64(const uint8_t *p) { double   v; memcpy(&v, p, 8); return v; }

typedef struct {
  const uint8_t *base;
  size_t msg_size;
  uint32_t nseg;
  const uint32_t *seg_lens; /* little-endian words per segment */
  size_t seg_off[64];       /* byte offset of segment i inside msg */
  size_t seg_len[64];       /* byte length of segment i */
} MsgView;

static int parse_msg_view(const uint8_t *buf, size_t buf_len, size_t pos, MsgView *mv) {
  if (pos + 8 > buf_len) return 0;
  uint32_t nseg = rd_u32(buf + pos) + 1;
  if (nseg == 0 || nseg > 64) return 0;
  size_t hdr = (4 + 4 * (size_t)nseg + 7) & ~(size_t)7;
  if (pos + hdr > buf_len) return 0;
  size_t cur = hdr;
  for (uint32_t i = 0; i < nseg; i++) {
    size_t sl = (size_t)rd_u32(buf + pos + 4 + 4 * i) * 8;
    mv->seg_off[i] = cur;
    mv->seg_len[i] = sl;
    cur += sl;
    if (pos + cur > buf_len) return 0;
  }
  mv->base = buf + pos;
  mv->msg_size = cur;
  mv->nseg = nseg;
  return 1;
}

/* Resolve a Cap'n Proto pointer at (seg, ptr_off_in_seg).
   Handles near pointers (tag 0/1) and single/double far pointers (tag 2).
   Outputs target (t_seg, t_off_in_seg, raw_ptr_word_describing_target).
   Returns 1 on success, 0 on null/invalid. */
static int follow_ptr(const MsgView *mv, uint32_t seg, size_t ptr_off,
                      uint32_t *out_seg, size_t *out_off, uint64_t *out_word) {
  if (seg >= mv->nseg || ptr_off + 8 > mv->seg_len[seg]) return 0;
  uint64_t w = rd_u64(mv->base + mv->seg_off[seg] + ptr_off);
  if (w == 0) return 0;
  uint32_t tag = (uint32_t)(w & 3ULL);
  if (tag == 0 || tag == 1) {
    int32_t delta = ((int32_t)(uint32_t)(w & 0xFFFFFFFFULL)) >> 2;
    int64_t toff = (int64_t)ptr_off + 8 + (int64_t)delta * 8;
    if (toff < 0 || (size_t)toff > mv->seg_len[seg]) return 0;
    *out_seg = seg;
    *out_off = (size_t)toff;
    *out_word = w;
    return 1;
  }
  if (tag == 2) {
    uint32_t is_double = (uint32_t)((w >> 2) & 1ULL);
    uint32_t pad_off_words = (uint32_t)((w >> 3) & 0x1FFFFFFFULL);
    uint32_t tseg = (uint32_t)(w >> 32);
    size_t pad_off = (size_t)pad_off_words * 8;
    if (tseg >= mv->nseg || pad_off + (is_double ? 16 : 8) > mv->seg_len[tseg]) return 0;
    if (!is_double) {
      return follow_ptr(mv, tseg, pad_off, out_seg, out_off, out_word);
    } else {
      uint64_t w0 = rd_u64(mv->base + mv->seg_off[tseg] + pad_off);
      uint64_t w1 = rd_u64(mv->base + mv->seg_off[tseg] + pad_off + 8);
      if ((w0 & 3ULL) != 2) return 0;
      uint32_t fseg = (uint32_t)(w0 >> 32);
      size_t foff = (size_t)((w0 >> 3) & 0x1FFFFFFFULL) * 8;
      if (fseg >= mv->nseg || foff > mv->seg_len[fseg]) return 0;
      *out_seg = fseg;
      *out_off = foff;
      *out_word = w1;
      return 1;
    }
  }
  return 0;
}

/* 1. Single-pass scan of Cap'n Proto log stream.
   Writes message offsets, sizes, logMonoTime (int64), and union discriminant (int32, -1 if invalid).
   Returns number of messages parsed, or -1 if out capacity exceeded (writes needed count into *out_count). */
int scan_stream(const uint8_t *buf, size_t buf_len, uint32_t disc_byte_off,
                int64_t *out_off, int64_t *out_size, int64_t *out_t, int32_t *out_disc,
                size_t cap, size_t *out_count) {
  size_t pos = 0, n = 0;
  MsgView mv;
  while (pos + 8 <= buf_len) {
    if (!parse_msg_view(buf, buf_len, pos, &mv)) break;
    if (n >= cap) { *out_count = n; return -1; }
    uint32_t rseg = 0;
    size_t roff = 0;
    uint64_t rword = 0;
    int64_t tm = 0;
    int32_t disc = -1;
    if (follow_ptr(&mv, 0, 0, &rseg, &roff, &rword) && (rword & 3ULL) == 0) {
      uint16_t dw = (uint16_t)((rword >> 32) & 0xFFFFULL);
      size_t dbytes = (size_t)dw * 8;
      if (roff + dbytes <= mv.seg_len[rseg]) {
        const uint8_t *dp = mv.base + mv.seg_off[rseg] + roff;
        if (dbytes >= 8) tm = rd_i64(dp);
        if ((size_t)disc_byte_off + 2 <= dbytes) disc = (int32_t)rd_u16(dp + disc_byte_off);
      }
    }
    out_off[n] = (int64_t)pos;
    out_size[n] = (int64_t)mv.msg_size;
    out_t[n] = tm;
    out_disc[n] = disc;
    n++;
    pos += mv.msg_size;
  }
  *out_count = n;
  return 0;
}

/* 2. Count total CAN frames and total payload bytes across selected can/sendcan messages. */
int count_can(const uint8_t *buf, size_t buf_len,
              const int64_t *msg_offs, const int64_t *msg_sizes, size_t n_msgs,
              uint32_t dat_ptr_idx, size_t *out_frames, size_t *out_bytes) {
  size_t nf = 0, nb = 0;
  MsgView mv;
  for (size_t m = 0; m < n_msgs; m++) {
    if (!parse_msg_view(buf, buf_len, (size_t)msg_offs[m], &mv)) continue;
    uint32_t rseg = 0; size_t roff = 0; uint64_t rword = 0;
    if (!follow_ptr(&mv, 0, 0, &rseg, &roff, &rword) || (rword & 3ULL) != 0) continue;
    uint16_t rdw = (uint16_t)((rword >> 32) & 0xFFFFULL);
    uint16_t rpw = (uint16_t)((rword >> 48) & 0xFFFFULL);
    if (rpw < 1) continue;
    uint32_t lseg = 0; size_t loff = 0; uint64_t lword = 0;
    if (!follow_ptr(&mv, rseg, roff + (size_t)rdw * 8, &lseg, &loff, &lword) || (lword & 3ULL) != 1) continue;
    uint32_t elem_sz = (uint32_t)((lword >> 32) & 7ULL);
    if (elem_sz != 7) continue; /* composite struct list */
    if (loff + 8 > mv.seg_len[lseg]) continue;
    uint64_t tag = rd_u64(mv.base + mv.seg_off[lseg] + loff);
    if ((tag & 3ULL) != 0) continue;
    uint32_t count = (uint32_t)((tag >> 2) & 0x3FFFFFFFULL);
    uint16_t edw = (uint16_t)((tag >> 32) & 0xFFFFULL);
    uint16_t epw = (uint16_t)((tag >> 48) & 0xFFFFULL);
    size_t stride = ((size_t)edw + (size_t)epw) * 8;
    size_t ebase = loff + 8;
    if (ebase + (size_t)count * stride > mv.seg_len[lseg]) continue;
    nf += count;
    if (dat_ptr_idx < epw) {
      for (uint32_t i = 0; i < count; i++) {
        size_t po = ebase + (size_t)i * stride + ((size_t)edw + (size_t)dat_ptr_idx) * 8;
        uint32_t dseg = 0; size_t doff = 0; uint64_t dword = 0;
        if (follow_ptr(&mv, lseg, po, &dseg, &doff, &dword) && (dword & 3ULL) == 1) {
          uint32_t dsz = (uint32_t)((dword >> 32) & 7ULL);
          if (dsz == 2) {
            uint32_t dlen = (uint32_t)(dword >> 35);
            if (doff + dlen <= mv.seg_len[dseg]) nb += dlen;
          }
        }
      }
    }
  }
  *out_frames = nf;
  *out_bytes = nb;
  return 0;
}

/* 3. Extract CAN frames from selected messages into preallocated arrays. */
int extract_can(const uint8_t *buf, size_t buf_len,
                const int64_t *msg_offs, const int64_t *msg_sizes, size_t n_msgs,
                uint32_t addr_off, uint32_t src_off, uint32_t dat_ptr_idx,
                int64_t *out_t, int64_t *out_addr, int64_t *out_bus, int64_t *out_len,
                uint8_t *out_data, size_t max_frames, size_t max_bytes,
                size_t *out_nframes, size_t *out_nbytes) {
  size_t nf = 0, nb = 0;
  MsgView mv;
  for (size_t m = 0; m < n_msgs; m++) {
    if (!parse_msg_view(buf, buf_len, (size_t)msg_offs[m], &mv)) continue;
    uint32_t rseg = 0; size_t roff = 0; uint64_t rword = 0;
    if (!follow_ptr(&mv, 0, 0, &rseg, &roff, &rword) || (rword & 3ULL) != 0) continue;
    uint16_t rdw = (uint16_t)((rword >> 32) & 0xFFFFULL);
    uint16_t rpw = (uint16_t)((rword >> 48) & 0xFFFFULL);
    if (rpw < 1 || roff + (size_t)rdw * 8 > mv.seg_len[rseg]) continue;
    int64_t tm = (rdw >= 1) ? rd_i64(mv.base + mv.seg_off[rseg] + roff) : 0;
    uint32_t lseg = 0; size_t loff = 0; uint64_t lword = 0;
    if (!follow_ptr(&mv, rseg, roff + (size_t)rdw * 8, &lseg, &loff, &lword) || (lword & 3ULL) != 1) continue;
    uint32_t elem_sz = (uint32_t)((lword >> 32) & 7ULL);
    if (elem_sz != 7 || loff + 8 > mv.seg_len[lseg]) continue;
    uint64_t tag = rd_u64(mv.base + mv.seg_off[lseg] + loff);
    if ((tag & 3ULL) != 0) continue;
    uint32_t count = (uint32_t)((tag >> 2) & 0x3FFFFFFFULL);
    uint16_t edw = (uint16_t)((tag >> 32) & 0xFFFFULL);
    uint16_t epw = (uint16_t)((tag >> 48) & 0xFFFFULL);
    size_t edbytes = (size_t)edw * 8;
    size_t stride = ((size_t)edw + (size_t)epw) * 8;
    size_t ebase = loff + 8;
    if (ebase + (size_t)count * stride > mv.seg_len[lseg]) continue;
    for (uint32_t i = 0; i < count; i++) {
      if (nf >= max_frames) { *out_nframes = nf; *out_nbytes = nb; return -1; }
      size_t eo = ebase + (size_t)i * stride;
      const uint8_t *ep = mv.base + mv.seg_off[lseg] + eo;
      uint32_t addr = ((size_t)addr_off + 4 <= edbytes) ? rd_u32(ep + addr_off) : 0;
      uint8_t src = ((size_t)src_off + 1 <= edbytes) ? ep[src_off] : 0;
      uint32_t dlen = 0;
      if (dat_ptr_idx < epw) {
        size_t po = eo + edbytes + (size_t)dat_ptr_idx * 8;
        uint32_t dseg = 0; size_t doff = 0; uint64_t dword = 0;
        if (follow_ptr(&mv, lseg, po, &dseg, &doff, &dword) && (dword & 3ULL) == 1) {
          if (((dword >> 32) & 7ULL) == 2) {
            uint32_t cand = (uint32_t)(dword >> 35);
            if (doff + cand <= mv.seg_len[dseg] && nb + cand <= max_bytes) {
              memcpy(out_data + nb, mv.base + mv.seg_off[dseg] + doff, cand);
              nb += cand;
              dlen = cand;
            }
          }
        }
      }
      out_t[nf] = tm;
      out_addr[nf] = (int64_t)addr;
      out_bus[nf] = (int64_t)src;
      out_len[nf] = (int64_t)dlen;
      nf++;
    }
  }
  *out_nframes = nf;
  *out_nbytes = nb;
  return 0;
}

/* 4. Extract a scalar primitive or enum field along a fixed struct pointer chain.
   kind: 0=bool, 1=i8, 2=u8, 3=i16, 4=u16/enum, 5=i32, 6=u32, 7=i64, 8=u64, 9=f32, 10=f64.
   default_bits: raw wire XOR default value (64-bit).
   Writes float64 (for f32/f64), int64 (for ints/uints/enum), or uint8 (for bool) to out_buf. */
int extract_scalar(const uint8_t *buf, size_t buf_len,
                   const int64_t *msg_offs, size_t n_msgs,
                   const int32_t *ptr_chain, int n_ptrs,
                   uint32_t byte_off, uint32_t bit_off, int kind, uint64_t def_bits,
                   void *out_buf) {
  MsgView mv;
  for (size_t m = 0; m < n_msgs; m++) {
    uint64_t raw = 0;
    if (parse_msg_view(buf, buf_len, (size_t)msg_offs[m], &mv)) {
      uint32_t seg = 0; size_t off = 0; uint64_t word = 0;
      int ok = follow_ptr(&mv, 0, 0, &seg, &off, &word) && (word & 3ULL) == 0;
      for (int k = 0; ok && k < n_ptrs; k++) {
        uint16_t dw = (uint16_t)((word >> 32) & 0xFFFFULL);
        uint16_t pw = (uint16_t)((word >> 48) & 0xFFFFULL);
        int32_t pidx = ptr_chain[k];
        if (pidx < 0 || pidx >= (int32_t)pw) { ok = 0; break; }
        ok = follow_ptr(&mv, seg, off + ((size_t)dw + (size_t)pidx) * 8, &seg, &off, &word) && (word & 3ULL) == 0;
      }
      if (ok) {
        uint16_t dw = (uint16_t)((word >> 32) & 0xFFFFULL);
        size_t dbytes = (size_t)dw * 8;
        if (off + dbytes <= mv.seg_len[seg]) {
          const uint8_t *dp = mv.base + mv.seg_off[seg] + off;
          if (kind == 0) {
            if (byte_off < dbytes) raw = (dp[byte_off] >> bit_off) & 1ULL;
          } else if (kind == 1 || kind == 2) {
            if (byte_off + 1 <= dbytes) raw = dp[byte_off];
          } else if (kind == 3 || kind == 4) {
            if (byte_off + 2 <= dbytes) raw = rd_u16(dp + byte_off);
          } else if (kind == 5 || kind == 6 || kind == 9) {
            if (byte_off + 4 <= dbytes) raw = rd_u32(dp + byte_off);
          } else {
            if (byte_off + 8 <= dbytes) raw = rd_u64(dp + byte_off);
          }
        }
      }
    }
    raw ^= def_bits;
    switch (kind) {
      case 0: ((uint8_t *)out_buf)[m] = (uint8_t)(raw & 1ULL); break;
      case 1: ((int64_t *)out_buf)[m] = (int64_t)(int8_t)(raw & 0xFFULL); break;
      case 2: ((int64_t *)out_buf)[m] = (int64_t)(uint8_t)(raw & 0xFFULL); break;
      case 3: ((int64_t *)out_buf)[m] = (int64_t)(int16_t)(raw & 0xFFFFULL); break;
      case 4: ((int64_t *)out_buf)[m] = (int64_t)(uint16_t)(raw & 0xFFFFULL); break;
      case 5: ((int64_t *)out_buf)[m] = (int64_t)(int32_t)(raw & 0xFFFFFFFFULL); break;
      case 6: ((int64_t *)out_buf)[m] = (int64_t)(uint32_t)(raw & 0xFFFFFFFFULL); break;
      case 7: ((int64_t *)out_buf)[m] = (int64_t)raw; break;
      case 8: ((int64_t *)out_buf)[m] = (int64_t)raw; break;
      case 9: {
        uint32_t u = (uint32_t)raw; float fv; memcpy(&fv, &u, 4);
        ((double *)out_buf)[m] = (double)fv; break;
      }
      case 10: {
        double dv; memcpy(&dv, &raw, 8);
        ((double *)out_buf)[m] = dv; break;
      }
    }
  }
  return 0;
}

/* 5. Fast DBC signal decoder matching opendbc parse_can_buffer bit math. */
int decode_dbc(const uint8_t *buf, const int64_t *offs, const int64_t *lens, size_t n_frames,
               int lsb, int msb, int size, int is_little_endian, int is_signed,
               double factor, double offset, double *out_v) {
  for (size_t f = 0; f < n_frames; f++) {
    const uint8_t *dat = buf + offs[f];
    int dlen = (int)lens[f];
    int64_t tmp = 0;
    if (is_little_endian) {
      int start_byte = lsb / 8;
      int end_byte = msb / 8;
      int shift = 0;
      for (int i = start_byte; i <= end_byte && i < dlen; i++) {
        uint8_t b = dat[i];
        int lo = (i == start_byte) ? (lsb % 8) : 0;
        int hi = (i == end_byte) ? (msb % 8) : 7;
        int bits = hi - lo + 1;
        uint64_t mask = (bits == 8) ? 0xFFULL : ((1ULL << bits) - 1ULL);
        tmp |= (int64_t)(((uint64_t)(b >> lo) & mask) << shift);
        shift += bits;
      }
    } else {
      /* Motorola big-endian: walk from msb byte down to lsb byte */
      int start_byte = msb / 8;
      int end_byte = lsb / 8;
      for (int i = start_byte; i <= end_byte && i < dlen; i++) {
        uint8_t b = dat[i];
        int hi = (i == start_byte) ? (msb % 8) : 7;
        int lo = (i == end_byte) ? (lsb % 8) : 0;
        int bits = hi - lo + 1;
        uint64_t mask = (bits == 8) ? 0xFFULL : ((1ULL << bits) - 1ULL);
        tmp = (tmp << bits) | (int64_t)((uint64_t)(b >> lo) & mask);
      }
    }
    if (is_signed && size < 64 && ((tmp >> (size - 1)) & 1LL)) {
      tmp -= (1LL << size);
    }
    out_v[f] = (double)tmp * factor + offset;
  }
  return 0;
}

/* 6. Single-pass O(N) hash aggregation of CAN frames by (bus, addr) -> (count, max_dlc).
   Returns 0 on success, -1 if table capacity exceeded. */
int summarize_can(const int64_t *addr, const int64_t *bus, const int64_t *ln, size_t n,
                  int64_t bus_filter, int64_t *out_keys, int64_t *out_cnt, int64_t *out_dlc,
                  size_t cap, size_t *out_n) {
  /* Open-addressed hash table of size 8192 (power of 2) on stack */
  enum { HT_SIZE = 8192, HT_MASK = HT_SIZE - 1 };
  uint64_t ht_key[HT_SIZE];
  int32_t ht_idx[HT_SIZE];
  memset(ht_idx, -1, sizeof(ht_idx));
  size_t uniq = 0;
  for (size_t i = 0; i < n; i++) {
    int64_t b = bus[i];
    if (bus_filter >= 0 && b != bus_filter) continue;
    uint64_t k = ((uint64_t)b << 32) | ((uint64_t)addr[i] & 0xFFFFFFFFULL);
    uint32_t h = (uint32_t)((k ^ (k >> 17) ^ (k >> 33)) * 2654435761ULL) & HT_MASK;
    for (int probe = 0; probe < HT_SIZE; probe++) {
      uint32_t slot = (h + (uint32_t)probe) & HT_MASK;
      int32_t idx = ht_idx[slot];
      if (idx < 0) {
        if (uniq >= cap || uniq >= HT_SIZE / 2) return -1;
        ht_key[slot] = k;
        ht_idx[slot] = (int32_t)uniq;
        out_keys[uniq] = (int64_t)k;
        out_cnt[uniq] = 1;
        out_dlc[uniq] = ln[i];
        uniq++;
        break;
      }
      if (ht_key[slot] == k) {
        out_cnt[idx]++;
        if (ln[i] > out_dlc[idx]) out_dlc[idx] = ln[i];
        break;
      }
    }
  }
  *out_n = uniq;
  return 0;
}

/* 7. Linear 2-way merge of two time-sorted CAN streams (rx first on ties), filtering bus < 8. */
int merge_can_sorted(const int64_t *t0, const int64_t *a0, const int64_t *b0, const int64_t *o0, const int64_t *l0, size_t n0,
                     const int64_t *t1, const int64_t *a1, const int64_t *b1, const int64_t *o1, const int64_t *l1, size_t n1,
                     int64_t buf0_len,
                     int64_t *ot, int64_t *okind, int64_t *oa, int64_t *ob, int64_t *oo, int64_t *ol,
                     size_t *out_n) {
  size_t i = 0, j = 0, w = 0;
  while (i < n0 && b0[i] >= 8) i++;
  while (j < n1 && b1[j] >= 8) j++;
  while (i < n0 && j < n1) {
    if (t0[i] <= t1[j]) {
      ot[w] = t0[i]; okind[w] = 0; oa[w] = a0[i]; ob[w] = b0[i]; oo[w] = o0[i]; ol[w] = l0[i];
      w++; i++;
      while (i < n0 && b0[i] >= 8) i++;
    } else {
      ot[w] = t1[j]; okind[w] = 1; oa[w] = a1[j]; ob[w] = b1[j]; oo[w] = o1[j] + buf0_len; ol[w] = l1[j];
      w++; j++;
      while (j < n1 && b1[j] >= 8) j++;
    }
  }
  while (i < n0) {
    ot[w] = t0[i]; okind[w] = 0; oa[w] = a0[i]; ob[w] = b0[i]; oo[w] = o0[i]; ol[w] = l0[i];
    w++; i++;
    while (i < n0 && b0[i] >= 8) i++;
  }
  while (j < n1) {
    ot[w] = t1[j]; okind[w] = 1; oa[w] = a1[j]; ob[w] = b1[j]; oo[w] = o1[j] + buf0_len; ol[w] = l1[j];
    w++; j++;
    while (j < n1 && b1[j] >= 8) j++;
  }
  *out_n = w;
  return 0;
}
"""

_LIB_LOCK = threading.Lock()
_LIB = None
_LIB_FAILED = False


def get_lib():
  global _LIB, _LIB_FAILED
  if _LIB is not None:
    return _LIB
  if _LIB_FAILED:
    return None
  with _LIB_LOCK:
    if _LIB is not None:
      return _LIB
    if _LIB_FAILED:
      return None
    cc = shutil.which("cc") or shutil.which("gcc")
    if not cc:
      _LIB_FAILED = True
      return None
    cache = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "logreader_mcp" / "native"
    cache.mkdir(parents=True, exist_ok=True)
    h = hashlib.sha1(_C_SRC.encode()).hexdigest()[:16]
    so = cache / f"fast_capnp_{h}.so"
    if not so.exists():
      src = cache / f".fast_capnp_{h}_{os.getpid()}.c"
      tmp_so = cache / f".fast_capnp_{h}_{os.getpid()}.so"
      try:
        src.write_text(_C_SRC)
        subprocess.check_call([cc, "-O3", "-fPIC", "-shared", "-std=c11", str(src), "-o", str(tmp_so)],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        os.replace(tmp_so, so)
      except Exception:
        _LIB_FAILED = True
        return None
      finally:
        src.unlink(missing_ok=True)
        tmp_so.unlink(missing_ok=True)
    lib = ctypes.CDLL(str(so))
    c_u8_p = ctypes.c_void_p
    c_i64_p = ctypes.c_void_p
    c_i32_p = ctypes.c_void_p
    c_sz_p = ctypes.POINTER(ctypes.c_size_t)

    lib.scan_stream.argtypes = [c_u8_p, ctypes.c_size_t, ctypes.c_uint32,
                                c_i64_p, c_i64_p, c_i64_p, c_i32_p, ctypes.c_size_t, c_sz_p]
    lib.scan_stream.restype = ctypes.c_int

    lib.count_can.argtypes = [c_u8_p, ctypes.c_size_t, c_i64_p, c_i64_p, ctypes.c_size_t,
                              ctypes.c_uint32, c_sz_p, c_sz_p]
    lib.count_can.restype = ctypes.c_int

    lib.extract_can.argtypes = [c_u8_p, ctypes.c_size_t, c_i64_p, c_i64_p, ctypes.c_size_t,
                                ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32,
                                c_i64_p, c_i64_p, c_i64_p, c_i64_p, c_u8_p,
                                ctypes.c_size_t, ctypes.c_size_t, c_sz_p, c_sz_p]
    lib.extract_can.restype = ctypes.c_int

    lib.extract_scalar.argtypes = [c_u8_p, ctypes.c_size_t, c_i64_p, ctypes.c_size_t,
                                   c_i32_p, ctypes.c_int, ctypes.c_uint32, ctypes.c_uint32,
                                   ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p]
    lib.extract_scalar.restype = ctypes.c_int

    lib.decode_dbc.argtypes = [c_u8_p, c_i64_p, c_i64_p, ctypes.c_size_t,
                               ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                               ctypes.c_double, ctypes.c_double, ctypes.c_void_p]
    lib.decode_dbc.restype = ctypes.c_int

    lib.summarize_can.argtypes = [c_i64_p, c_i64_p, c_i64_p, ctypes.c_size_t,
                                  ctypes.c_int64, c_i64_p, c_i64_p, c_i64_p, ctypes.c_size_t, c_sz_p]
    lib.summarize_can.restype = ctypes.c_int

    lib.merge_can_sorted.argtypes = [c_i64_p, c_i64_p, c_i64_p, c_i64_p, c_i64_p, ctypes.c_size_t,
                                     c_i64_p, c_i64_p, c_i64_p, c_i64_p, c_i64_p, ctypes.c_size_t,
                                     ctypes.c_int64,
                                     c_i64_p, c_i64_p, c_i64_p, c_i64_p, c_i64_p, c_i64_p, c_sz_p]
    lib.merge_can_sorted.restype = ctypes.c_int

    _LIB = lib
    return _LIB


def _buf_ptr(dat) -> tuple[ctypes.c_void_p, int, object]:
  """Return (pointer, length, keepalive) for bytes, bytearray, mmap, or numpy uint8 array."""
  arr = np.frombuffer(dat, dtype=np.uint8)
  return arr.ctypes.data, int(arr.nbytes), arr


# Schema introspection cache for Event and CanData
_SCHEMA_INFO: dict | None = None


def _event_schema_info(capnp_log) -> dict:
  global _SCHEMA_INFO
  if _SCHEMA_INFO is not None:
    return _SCHEMA_INFO
  ev = capnp_log.Event.schema.node.struct
  disc_byte_off = int(ev.discriminantOffset) * 2
  disc_to_name: dict[int, str] = {}
  for f in ev.fields:
    dv = int(f.discriminantValue)
    if dv != 65535:
      disc_to_name[dv] = f.name
  cd = capnp_log.CanData.schema.node.struct
  addr_off, src_off, dat_ptr_idx = 0, 6, 0
  for f in cd.fields:
    if f.which() != "slot":
      continue
    if f.name == "address":
      addr_off = int(f.slot.offset) * 4
    elif f.name == "src":
      src_off = int(f.slot.offset)
    elif f.name == "dat":
      dat_ptr_idx = int(f.slot.offset)
  _SCHEMA_INFO = {
    "disc_byte_off": disc_byte_off,
    "disc_to_name": disc_to_name,
    "addr_off": addr_off,
    "src_off": src_off,
    "dat_ptr_idx": dat_ptr_idx,
  }
  return _SCHEMA_INFO


def scan_segment_fast(dat, capnp_log) -> dict | None:
  lib = get_lib()
  if lib is None:
    return None
  info = _event_schema_info(capnp_log)
  ptr, nbytes, _keep = _buf_ptr(dat)
  # Estimate message count (typical rlog avg ~250-500 bytes/msg); grow if needed
  cap = max(4096, nbytes // 64)
  while True:
    offs = np.empty(cap, dtype=np.int64)
    sizes = np.empty(cap, dtype=np.int64)
    ts = np.empty(cap, dtype=np.int64)
    discs = np.empty(cap, dtype=np.int32)
    out_n = ctypes.c_size_t(0)
    rc = lib.scan_stream(ptr, nbytes, info["disc_byte_off"],
                         offs.ctypes.data, sizes.ctypes.data, ts.ctypes.data, discs.ctypes.data,
                         cap, ctypes.byref(out_n))
    if rc == 0:
      n = int(out_n.value)
      offs, sizes, ts, discs = offs[:n], sizes[:n], ts[:n], discs[:n]
      break
    cap *= 2
  d2n = info["disc_to_name"]
  uniq = np.unique(discs)
  names = sorted({d2n.get(int(d), "") for d in uniq})
  name_to_code = {nm: i for i, nm in enumerate(names)}
  max_d = max((int(d) for d in uniq if d >= 0), default=0)
  lut = np.full(max_d + 2, name_to_code.get("", 0), dtype=np.int32)
  for d in uniq:
    di = int(d)
    if di >= 0:
      lut[di] = name_to_code[d2n.get(di, "")]
  which = np.where(discs >= 0, lut[np.clip(discs, 0, max_d + 1)], name_to_code.get("", 0)).astype(np.int32)
  return {"names": names, "which": which, "t": ts, "off": offs, "size": sizes}


def extract_can_fast(dat, msg_offs: np.ndarray, msg_sizes: np.ndarray, capnp_log):
  lib = get_lib()
  if lib is None:
    return None
  n_msgs = len(msg_offs)
  if n_msgs == 0:
    empty = np.zeros(0, dtype=np.int64)
    return empty, empty, empty, empty, b""
  info = _event_schema_info(capnp_log)
  ptr, nbytes, _keep = _buf_ptr(dat)
  offs_c = np.ascontiguousarray(msg_offs, dtype=np.int64)
  sizes_c = np.ascontiguousarray(msg_sizes, dtype=np.int64)
  nf = ctypes.c_size_t(0)
  nb = ctypes.c_size_t(0)
  lib.count_can(ptr, nbytes, offs_c.ctypes.data, sizes_c.ctypes.data, n_msgs,
                info["dat_ptr_idx"], ctypes.byref(nf), ctypes.byref(nb))
  n_frames, n_bytes = int(nf.value), int(nb.value)
  if n_frames == 0:
    empty = np.zeros(0, dtype=np.int64)
    return empty, empty, empty, empty, b""
  out_t = np.empty(n_frames, dtype=np.int64)
  out_a = np.empty(n_frames, dtype=np.int64)
  out_b = np.empty(n_frames, dtype=np.int64)
  out_l = np.empty(n_frames, dtype=np.int64)
  out_d = np.empty(max(1, n_bytes), dtype=np.uint8)
  got_f = ctypes.c_size_t(0)
  got_b = ctypes.c_size_t(0)
  rc = lib.extract_can(ptr, nbytes, offs_c.ctypes.data, sizes_c.ctypes.data, n_msgs,
                       info["addr_off"], info["src_off"], info["dat_ptr_idx"],
                       out_t.ctypes.data, out_a.ctypes.data, out_b.ctypes.data, out_l.ctypes.data,
                       out_d.ctypes.data, n_frames, max(1, n_bytes),
                       ctypes.byref(got_f), ctypes.byref(got_b))
  if rc != 0:
    return None
  gf, gb = int(got_f.value), int(got_b.value)
  return out_t[:gf], out_a[:gf], out_b[:gf], out_l[:gf], out_d[:gb].tobytes()


# Cap'n Proto primitive type mapping -> (kind_int, stride_bytes, numpy_dtype, default_bits_fn)
_PRIM_MAP = {
  "bool": (0, 0, np.bool_),
  "int8": (1, 1, np.int64),
  "uint8": (2, 1, np.int64),
  "int16": (3, 2, np.int64),
  "uint16": (4, 2, np.int64),
  "enum": (4, 2, np.int64),
  "int32": (5, 4, np.int64),
  "uint32": (6, 4, np.int64),
  "int64": (7, 8, np.int64),
  "uint64": (8, 8, np.int64),
  "float32": (9, 4, np.float64),
  "float64": (10, 8, np.float64),
}

_FIELD_PLAN_CACHE: dict[tuple[str, str], dict | None] = {}


def _default_bits(slot, tname: str) -> int:
  dv = slot.defaultValue
  w = dv.which()
  if w == "bool":
    return 1 if dv.bool else 0
  if w == "int8":
    return int(dv.int8) & 0xFF
  if w == "uint8":
    return int(dv.uint8) & 0xFF
  if w == "int16":
    return int(dv.int16) & 0xFFFF
  if w == "uint16":
    return int(dv.uint16) & 0xFFFF
  if w == "enum":
    return int(dv.enum) & 0xFFFF
  if w == "int32":
    return int(dv.int32) & 0xFFFFFFFF
  if w == "uint32":
    return int(dv.uint32) & 0xFFFFFFFF
  if w == "int64":
    return int(dv.int64) & 0xFFFFFFFFFFFFFFFF
  if w == "uint64":
    return int(dv.uint64) & 0xFFFFFFFFFFFFFFFF
  if w == "float32":
    return struct.unpack("<I", struct.pack("<f", float(dv.float32)))[0]
  if w == "float64":
    return struct.unpack("<Q", struct.pack("<d", float(dv.float64)))[0]
  return 0


def _resolve_scalar_plan(capnp_log, service: str, path: str) -> dict | None:
  key = (service, path)
  if key in _FIELD_PLAN_CACHE:
    return _FIELD_PLAN_CACHE[key]
  try:
    schema = capnp_log.Event.schema
    parts = [service, *path.split("/")]
    ptr_chain: list[int] = []
    cur_schema = schema
    for idx, part in enumerate(parts):
      if part.isdigit():
        _FIELD_PLAN_CACHE[key] = None
        return None
      fields = cur_schema.fields
      if part not in fields:
        _FIELD_PLAN_CACHE[key] = None
        return None
      f = fields[part]
      proto = f.proto
      # If this field is inside a union (except the top-level Event union which we already filtered by service),
      # bail to pycapnp so union discriminant is checked cleanly
      if idx > 0 and int(proto.discriminantValue) != 65535:
        _FIELD_PLAN_CACHE[key] = None
        return None
      if proto.which() == "group":
        # Group shares parent struct's data/pointer section (no pointer deref)
        cur_schema = f.schema
        continue
      if proto.which() != "slot":
        _FIELD_PLAN_CACHE[key] = None
        return None
      slot = proto.slot
      tname = slot.type.which()
      if idx < len(parts) - 1:
        if tname != "struct":
          _FIELD_PLAN_CACHE[key] = None
          return None
        ptr_chain.append(int(slot.offset))
        cur_schema = f.schema
      else:
        if tname not in _PRIM_MAP:
          _FIELD_PLAN_CACHE[key] = None
          return None
        kind, stride, dtype = _PRIM_MAP[tname]
        off_units = int(slot.offset)
        if tname == "bool":
          byte_off, bit_off = off_units // 8, off_units % 8
        else:
          byte_off, bit_off = off_units * stride, 0
        def_bits = _default_bits(slot, tname)
        enum_names = None
        if tname == "enum":
          enum_names = {int(v): str(k) for k, v in f.schema.enumerants.items()}
        plan = {
          "ptr_chain": np.array(ptr_chain, dtype=np.int32),
          "byte_off": byte_off,
          "bit_off": bit_off,
          "kind": kind,
          "dtype": dtype,
          "def_bits": def_bits,
          "enum_names": enum_names,
        }
        _FIELD_PLAN_CACHE[key] = plan
        return plan
  except Exception:
    pass
  _FIELD_PLAN_CACHE[key] = None
  return None


def extract_scalar_field_fast(bufs: list, ix: dict, service: str, path: str, capnp_log) -> np.ndarray | None:
  lib = get_lib()
  if lib is None:
    return None
  plan = _resolve_scalar_plan(capnp_log, service, path)
  if plan is None:
    return None
  segs = ix["seg"]
  offs = ix["off"]
  n = len(offs)
  if n == 0:
    return np.zeros(0, dtype=plan["dtype"])
  out = np.empty(n, dtype=plan["dtype"])
  pchain = plan["ptr_chain"]
  pchain_ptr = pchain.ctypes.data if len(pchain) else 0
  # Process per segment in slices (index is grouped by time, usually monotonic by segment)
  for s_idx in range(len(bufs)):
    mask = np.flatnonzero(segs == s_idx)
    if len(mask) == 0:
      continue
    s_offs = np.ascontiguousarray(offs[mask], dtype=np.int64)
    s_out = np.empty(len(mask), dtype=plan["dtype"])
    ptr, nbytes, _keep = _buf_ptr(bufs[s_idx])
    lib.extract_scalar(ptr, nbytes, s_offs.ctypes.data, len(mask),
                       pchain_ptr, len(pchain), plan["byte_off"], plan["bit_off"],
                       plan["kind"], plan["def_bits"], s_out.ctypes.data)
    out[mask] = s_out
  if plan["enum_names"] is not None:
    en = plan["enum_names"]
    return np.array([en.get(int(v), str(int(v))) for v in out.tolist()])
  return out


def decode_dbc_fast(buf, offs: np.ndarray, lens: np.ndarray, sig) -> np.ndarray | None:
  lib = get_lib()
  if lib is None or getattr(sig, "type", 0) != 0 or sig.size > 64 or sig.size <= 0:
    return None
  n = len(offs)
  if n == 0:
    return np.zeros(0, dtype=np.float64)
  ptr, _, _keep = _buf_ptr(buf)
  offs_c = np.ascontiguousarray(offs, dtype=np.int64)
  lens_c = np.ascontiguousarray(lens, dtype=np.int64)
  out = np.empty(n, dtype=np.float64)
  lib.decode_dbc(ptr, offs_c.ctypes.data, lens_c.ctypes.data, n,
                 int(sig.lsb), int(sig.msb), int(sig.size),
                 1 if sig.is_little_endian else 0,
                 1 if sig.is_signed else 0,
                 float(sig.factor), float(sig.offset), out.ctypes.data)
  return out


def can_summary_fast(addr: np.ndarray, bus: np.ndarray, ln: np.ndarray,
                     bus_filter: int | None = None) -> tuple[np.ndarray, np.ndarray, np.ndarray] | None:
  lib = get_lib()
  if lib is None:
    return None
  n = len(addr)
  addr_c = np.ascontiguousarray(addr, dtype=np.int64)
  bus_c = np.ascontiguousarray(bus, dtype=np.int64)
  ln_c = np.ascontiguousarray(ln, dtype=np.int64)
  cap = 4096
  keys = np.empty(cap, dtype=np.int64)
  cnt = np.empty(cap, dtype=np.int64)
  dlc = np.empty(cap, dtype=np.int64)
  out_n = ctypes.c_size_t(0)
  rc = lib.summarize_can(addr_c.ctypes.data, bus_c.ctypes.data, ln_c.ctypes.data, n,
                         -1 if bus_filter is None else int(bus_filter),
                         keys.ctypes.data, cnt.ctypes.data, dlc.ctypes.data, cap, ctypes.byref(out_n))
  if rc != 0:
    return None
  m = int(out_n.value)
  order = np.argsort(keys[:m])
  return keys[:m][order], cnt[:m][order], dlc[:m][order]


def merge_can_sorted_fast(c, s) -> dict | None:
  lib = get_lib()
  if lib is None:
    return None
  if (len(c.t_ns) > 1 and not bool(np.all(c.t_ns[:-1] <= c.t_ns[1:]))) or (
      len(s.t_ns) > 1 and not bool(np.all(s.t_ns[:-1] <= s.t_ns[1:]))):
    return None
  t0, a0, b0, o0, l0 = (np.ascontiguousarray(x, dtype=np.int64) for x in (c.t_ns, c.addr, c.bus, c.off, c.ln))
  t1, a1, b1, o1, l1 = (np.ascontiguousarray(x, dtype=np.int64) for x in (s.t_ns, s.addr, s.bus, s.off, s.ln))
  max_n = len(t0) + len(t1)
  ot = np.empty(max_n, dtype=np.int64)
  okind = np.empty(max_n, dtype=np.int64)
  oa = np.empty(max_n, dtype=np.int64)
  ob = np.empty(max_n, dtype=np.int64)
  oo = np.empty(max_n, dtype=np.int64)
  ol = np.empty(max_n, dtype=np.int64)
  out_n = ctypes.c_size_t(0)
  lib.merge_can_sorted(t0.ctypes.data, a0.ctypes.data, b0.ctypes.data, o0.ctypes.data, l0.ctypes.data, len(t0),
                       t1.ctypes.data, a1.ctypes.data, b1.ctypes.data, o1.ctypes.data, l1.ctypes.data, len(t1),
                       len(c.buf),
                       ot.ctypes.data, okind.ctypes.data, oa.ctypes.data, ob.ctypes.data, oo.ctypes.data, ol.ctypes.data,
                       ctypes.byref(out_n))
  w = int(out_n.value)
  return {
    "t": ot[:w], "kind": okind[:w], "addr": oa[:w], "bus": ob[:w], "off": oo[:w], "len": ol[:w],
    "buf": c.buf[:] + s.buf[:],
  }
