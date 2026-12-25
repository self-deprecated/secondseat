// RGBA frame -> RGB PNG, for latency first: a row equal to the one above it becomes a few bytes
// (blank areas and borders make up most of a user interface), a row with few changed pixels lists
// just those, and any other row is stored as is.
//
// The image is split into bands that are encoded independently. An encoder keeps the bands of the
// previous frame, encodes only those with changed rows, and combines the bands' checksums.
#include <errno.h>
#include <fcntl.h>
#include <libdeflate.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/uio.h>
#include <unistd.h>
#include <zlib.h>
#ifdef __SSSE3__
#include <tmmintrin.h>
#endif

enum { HEAD = 43, TAIL = 25, IOVS = 1024 };

struct bits { uint32_t value, count; };

struct png {
    uint32_t w, h;
    size_t row, group, blocks;
    struct band { uint32_t adler, crc; size_t size; } *bands;
    size_t stride;         // of the bands in `out`
    uint8_t *out;
    struct bits *repeat;   // deflate codes for a row equal to the one above
    size_t repeats;
    size_t bands_cap, out_cap, repeat_cap;
    uint8_t head[HEAD], tail[TAIL];
};

static uint8_t *be32(uint8_t *p, uint32_t v) {
    p[0] = v >> 24, p[1] = v >> 16, p[2] = v >> 8, p[3] = v;
    return p + 4;
}

static uint8_t *end_chunk(uint8_t *type, uint8_t *end) {
    return be32(end, libdeflate_crc32(0, type, (size_t)(end - type)));
}

struct png *png_new(void) {
    return calloc(1, sizeof(struct png));
}

void png_reset(struct png *e) {
    free(e->bands);
    free(e->out);
    free(e->repeat);
    *e = (struct png){0};
}

void png_free(struct png *e) {
    if (e) png_reset(e);
    free(e);
}

// Huffman codes go most significant bit first into a stream that fills from the least.
static struct bits code(uint32_t value, uint32_t count) {
    uint32_t r = 0;
    for (uint32_t i = 0; i < count; i++) r |= (value >> i & 1) << (count - 1 - i);
    return (struct bits){r, count};
}

// `n` bytes at distance 1, where 3 <= n <= 258, with the fixed Huffman codes (RFC 1951, 3.2.5).
static struct bits match(uint32_t n) {
    uint32_t symbol, extra = 0, extra_bits = 0;
    if (n == 258) symbol = 285;
    else if (n < 11) symbol = 254 + n;
    else {
        uint32_t k = n - 3, top = 31 - (uint32_t)__builtin_clz(k);
        extra_bits = top - 2;
        symbol = 257 + 4 * extra_bits + (k >> extra_bits);
        extra = k & ((1u << extra_bits) - 1);
    }
    struct bits b = symbol < 280 ? code(symbol - 256, 7) : code(0xC0 + symbol - 280, 8);
    b.value |= extra << b.count;
    b.count += extra_bits + 5;  // followed by the five zero bits of distance 1
    return b;
}

// Keeps the allocation, and with it pages already faulted in, unless it is too small.
static int reserve(void *p, size_t *cap, size_t n) {
    void **old = p;
    if (n <= *cap) return 0;
    free(*old);
    *old = malloc(n);
    *cap = *old ? n : 0;
    return *old ? 0 : -1;
}

static int resize(struct png *e, uint32_t w, uint32_t h) {
    size_t row = 1 + (size_t)w * 3;
    e->w = e->h = 0, e->repeats = 0;
    if (!w || !h || row > 65535) return -1;
    size_t group = 65535 / row;  // so that a run of rows always fits one stored block
    e->row = row, e->group = group, e->blocks = (h + group - 1) / group;
    e->stride = (row + 16) * group + 64;
    if (reserve(&e->bands, &e->bands_cap, e->blocks * sizeof *e->bands) ||
        reserve(&e->out, &e->out_cap, e->blocks * e->stride) ||
        reserve(&e->repeat, &e->repeat_cap, (row / 258 + 6) * sizeof *e->repeat)) return -1;

    // Filter type 2 (difference from the row above), then only zeros.
    e->repeat[e->repeats++] = code(0x30 + 2, 8);
    e->repeat[e->repeats++] = code(0x30, 8);
    size_t zeros = row - 2;
    for (; zeros >= 258; zeros -= 258) e->repeat[e->repeats++] = match(258);
    if (zeros >= 3) e->repeat[e->repeats++] = match((uint32_t)zeros), zeros = 0;
    for (; zeros; zeros--) e->repeat[e->repeats++] = code(0x30, 8);

    // Combine adjacent codes once per width. The same sequence is
    // emitted for every row identical to its predecessor.
    size_t packed = 0;
    for (size_t i = 0; i < e->repeats; i++) {
        struct bits next = e->repeat[i];
        if (packed && e->repeat[packed - 1].count + next.count <= 32) {
            struct bits *prev = &e->repeat[packed - 1];
            prev->value |= next.value << prev->count;
            prev->count += next.count;
        } else e->repeat[packed++] = next;
    }
    e->repeats = packed;
    uint8_t *p = e->head;
    memcpy(p, "\x89PNG\r\n\x1a\n\0\0\0\rIHDR", 16);
    be32(be32(p + 16, w), h);
    memcpy(p + 24, "\x08\x02\0\0", 5);
    p = end_chunk(p + 12, p + 29);
    memcpy(p + 4, "IDAT\x78\x01", 6);
    e->w = w, e->h = h;
    return 0;
}

struct writer { uint8_t *p; uint64_t bits; uint32_t count; };

static inline void put(struct writer *o, struct bits b) {
    o->bits |= (uint64_t)b.value << o->count;
    o->count += b.count;
    // At most 32 new bits plus seven pending bits. Each band reserves
    // slack after its last row. Later writes overwrite the unused bytes.
    uint64_t word = o->bits;
#if __BYTE_ORDER__ == __ORDER_BIG_ENDIAN__
    word = __builtin_bswap64(word);
#endif
    memcpy(o->p, &word, sizeof word);
    unsigned bytes = o->count / 8;
    o->p += bytes;
    o->bits >>= 8 * bytes;
    o->count %= 8;
}

// Starts a stored block, which also aligns the stream to a byte.
static void stored(struct writer *o, size_t n) {
    put(o, (struct bits){0, 3});
    if (o->count) put(o, (struct bits){0, 8 - o->count});
    *o->p++ = n, *o->p++ = n >> 8, *o->p++ = ~n, *o->p++ = ~n >> 8;
}

static uint8_t *pack_row(uint8_t *p, const uint8_t *rgba, uint32_t w) {
    uint32_t x = 0;
    *p++ = 0;
#ifdef __SSSE3__
    const __m128i pack = _mm_setr_epi8(0,1,2,4,5,6,8,9,10,12,13,14,-1,-1,-1,-1);
    // The last four bytes of each store are overwritten by what follows, or are slack.
    for (; x + 4 <= w; x += 4, rgba += 16, p += 12) {
        __m128i pixels = _mm_loadu_si128((const __m128i *)rgba);
        _mm_storeu_si128((__m128i *)p, _mm_shuffle_epi8(pixels, pack));
    }
#endif
    for (; x < w; x++, p += 3, rgba += 4)
        memcpy(p, rgba, 3);
    return p;
}

// Fixed Huffman codes for every literal and every match length at distance 1.
static struct bits literals[256], matches[259];

__attribute__((constructor)) static void fill_codes(void) {
    for (uint32_t i = 0; i < 256; i++) literals[i] = i < 144 ? code(0x30 + i, 8) : code(0x190 + i - 144, 9);
    for (uint32_t i = 3; i < 259; i++) matches[i] = match(i);
}

static uint32_t pixel(const uint8_t *p) {
    uint32_t v;
    memcpy(&v, p, 4);
    return v;
}

// The first x in [x, w) where the pixels differ, or w.
static uint32_t skip_equal(const uint8_t *a, const uint8_t *b, uint32_t x, uint32_t w) {
    for (; x + 8 <= w; x += 8)
        if (memcmp(a + 4 * (size_t)x, b + 4 * (size_t)x, 32)) break;
    while (x < w && pixel(a + 4 * (size_t)x) == pixel(b + 4 * (size_t)x)) x++;
    return x;
}

static uint32_t count_different(const uint8_t *a, const uint8_t *b, uint32_t w) {
    uint32_t n = 0;
    for (uint32_t x = 0; x < w; x++) n += pixel(a + 4 * (size_t)x) != pixel(b + 4 * (size_t)x);
    return n;
}

// A row as differences from `ref`, which are zero nearly everywhere. `filter` tells the decoder
// what `ref` is: 1 for the same row one pixel earlier, 2 for the row above.
static void sparse_row(struct writer *o, const uint8_t *row, const uint8_t *ref, uint32_t w,
                       uint8_t filter, uint32_t *adler) {
    uint64_t a = (*adler & 0xffff) + filter, b = (*adler >> 16) + a;
    uint32_t x = 0;
    put(o, literals[filter]);
    if (filter == 1) {  // nothing precedes the first pixel
        for (int i = 0; i < 3; i++) put(o, literals[row[i]]), a += row[i], b += a;
        // Start after the leading RGB triplet. Keep both row
        // pointers inside the image even on the first scanline.
        row += 4;
        w--;
    }
    while (x < w) {
        uint32_t next = skip_equal(row, ref, x, w), zeros = (next - x) * 3;
        b += zeros * a;
        if (zeros) {
            put(o, literals[0]), zeros--;
            for (; zeros >= 258; zeros -= 258) put(o, matches[258]);
            if (zeros >= 3) put(o, matches[zeros]), zeros = 0;
            for (; zeros; zeros--) put(o, literals[0]);
        }
        for (x = next; x < w && pixel(row + 4 * (size_t)x) != pixel(ref + 4 * (size_t)x); x++) {
            // Three literals occupy at most 27 bits.
            struct bits rgb = {0};
            for (size_t i = 4 * (size_t)x; i < 4 * (size_t)x + 3; i++) {
                uint8_t v = (uint8_t)(row[i] - ref[i]);
                rgb.value |= literals[v].value << rgb.count;
                rgb.count += literals[v].count;
                a += v, b += a;
            }
            put(o, rgb);
        }
    }
    *adler = (uint32_t)(b % 65521) << 16 | (uint32_t)(a % 65521);
}

static void encode_band(struct png *e, const uint8_t *rgba, size_t b) {
    size_t pitch = (size_t)e->w * 4, y = b * e->group;
    size_t end = y + e->group < e->h ? y + e->group : e->h;
    uint8_t *start = e->out + b * e->stride;
    struct writer o = {.p = start};
    uint32_t adler = 1;
    int coded = 0;  // in a block with fixed Huffman codes
    for (size_t first = y; y < end;) {
        const uint8_t *row = rgba + y * pitch;
        // The first row never refers to the band above, which may change without this one.
        const uint8_t *ref = y > first ? row - pitch : row;
        int same = y > first && !memcmp(row, ref, pitch);
        // Prefer Up on text. At a long horizontal edge (panels,
        // separators, buttons), Sub may cost just a handful of runs
        // where Up would store the entire scanline uncompressed.
        uint32_t limit = e->w / 4;
        int up = y > first && (same || count_different(row, ref, e->w) <= limit);
        if (up || count_different(row + 4, row, e->w - 1) <= limit) {
            if (!coded) put(&o, (struct bits){2, 3}), coded = 1;
            if (same) {
                for (size_t i = 0; i < e->repeats; i++) put(&o, e->repeat[i]);
                uint32_t a = ((adler & 0xffff) + 2) % 65521;
                adler = (uint32_t)(((adler >> 16) + (uint64_t)e->row * a) % 65521) << 16 | a;
            } else {
                sparse_row(&o, row, up ? ref : row, e->w, up ? 2 : 1, &adler);
            }
            y++;
            continue;
        }
        if (coded) put(&o, (struct bits){0, 7}), coded = 0;  // end of block
        stored(&o, e->row);
        uint8_t *data = o.p;
        o.p = pack_row(o.p, row, e->w);
        adler = libdeflate_adler32(adler, data, e->row);
        y++;
    }
    if (coded) put(&o, (struct bits){0, 7});
    if (o.count) stored(&o, 0);
    e->bands[b].size = (size_t)(o.p - start);
    e->bands[b].adler = adler;
    e->bands[b].crc = libdeflate_crc32(0, start, e->bands[b].size);
}

static int write_all(int fd, struct iovec *v, int n) {
    while (n) {
        ssize_t k = writev(fd, v, n);
        if (k <= 0) return -1;
        for (; n && (size_t)k >= v->iov_len; v++, n--) k -= (ssize_t)v->iov_len;
        if (n) v->iov_base = (uint8_t *)v->iov_base + k, v->iov_len -= (size_t)k;
    }
    return 0;
}

// Encodes a frame of which only `rows` rows from `y` differ from the previous call, and writes it.
int png_write(struct png *e, const char *path, const uint8_t *rgba, uint32_t w, uint32_t h,
              uint32_t y, uint32_t rows) {
    if (e->w != w || e->h != h) {
        if (resize(e, w, h)) {
            png_reset(e);
            return -1;
        }
        y = 0, rows = h;
    }
    if (y > h || rows > h - y) return -1;
    if (rows) {
        for (size_t b = y / e->group; b <= (y + rows - 1) / e->group; b++)
            encode_band(e, rgba, b);
        size_t zlen = 2 + 5 + 4;
        uint32_t adler = 1, crc = libdeflate_crc32(0, e->head + HEAD - 6, 6);
        for (size_t b = 0; b < e->blocks; b++) {
            size_t n = b + 1 < e->blocks ? e->group : h - b * e->group;
            adler = adler32_combine(adler, e->bands[b].adler, (z_off_t)(n * e->row));
            crc = crc32_combine(crc, e->bands[b].crc, (z_off_t)e->bands[b].size);
            zlen += e->bands[b].size;
        }
        be32(e->head + HEAD - 10, (uint32_t)zlen);
        memcpy(e->tail, "\1\0\0\xff\xff", 5);  // empty final block
        uint8_t *p = be32(e->tail + 5, adler);
        p = be32(p, libdeflate_crc32(crc, e->tail, 9));
        memcpy(p, "\0\0\0\0IEND", 8);
        end_chunk(p + 4, p + 8);
    }

    if (!path) return 0;  // prepare the encoded bands without creating a file
    int fd = open(path, O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0644);
    if (fd < 0) return -1;
    struct iovec v[IOVS] = {{e->head, HEAD}};
    int n = 1, failed = 0;
    for (size_t b = 0; b < e->blocks && !failed; b++) {
        v[n++] = (struct iovec){e->out + b * e->stride, e->bands[b].size};
        if (n == IOVS) failed = write_all(fd, v, n), n = 0;
    }
    v[n++] = (struct iovec){e->tail, TAIL};
    failed = failed || write_all(fd, v, n);
    close(fd);
    return failed ? -1 : 0;
}

static const char *field(const char *reply, const char *name, uint32_t *value) {
    const char *p = strstr(reply, name);
    if (p) *value = (uint32_t)strtoul(p + strlen(name), NULL, 10);
    return p;
}

// Asks the compositor to bring `rgba` up to date, then encodes the changed rows and writes the PNG.
// Runs without the Python GIL from request to file. `frame` is {width, height, first dirty row, end, logical width};
// rows stay dirty until they are encoded. Returns 0, 1 with the compositor's error in `reply`,
// -1 if the connection failed, or -2 if the PNG could not be written.
// Declared in slot.h.
int frame_capture(int fd, const char *request, size_t n, struct png *e, const char *path, int encode,
                  const uint8_t *rgba, uint32_t frame[5], uint32_t *damage, char *reply, size_t cap) {
    while (n) {
        ssize_t k = send(fd, request, n, MSG_NOSIGNAL);
        if (k < 0 && errno == EINTR) continue;
        if (k <= 0) return -1;
        request += k, n -= (size_t)k;
    }
    size_t used = 0;
    while (!used || reply[used - 1] != '\n') {
        ssize_t k = used + 1 < cap ? recv(fd, reply + used, cap - 1 - used, 0) : 0;
        if (k < 0 && errno == EINTR) continue;
        if (k <= 0) return -1;
        used += (size_t)k;
    }
    reply[used] = 0;
    if (strncmp(reply, "{\"Ok\"", 5)) return 1;
    uint32_t w, h, y, rows;
    if (!field(reply, "\"width\":", &w) || !field(reply, "\"height\":", &h) ||
        !field(reply, "\"damage_y\":", &y) || !field(reply, "\"damage_height\":", &rows)) return -1;
    uint32_t logical = frame[4];
    if (!field(reply, "\"logical_width\":", &frame[4]) || !frame[4]) return -1;
    if (frame[0] != w || frame[1] != h || frame[4] != logical) {
        frame[2] = frame[3] = 0;  // drop dirty rows outside a shrunken window
        y = 0;
        rows = h;
    }
    frame[0] = w, frame[1] = h;
    if (rows) {
        if (frame[3] <= frame[2]) frame[2] = y, frame[3] = y + rows;
        if (y < frame[2]) frame[2] = y;
        if (y + rows > frame[3]) frame[3] = y + rows;
    }
    *damage = rows;
    if (!encode) return 0;
    if (png_write(e, path, rgba, w, h, frame[2], frame[3] - frame[2])) return -2;
    frame[2] = frame[3] = 0;
    return 0;
}

// How many 16x16 blocks differ from the last call with the same `sums`. Tells a blinking caret from a page.
int frame_blocks(const uint32_t *pixels, uint32_t width, uint32_t height, uint32_t *sums) {
    uint32_t columns = (width + 15) / 16;
    int changed = 0;
    for (uint32_t top = 0; top < height; top += 16) {
        for (uint32_t column = 0; column < columns; column++) {
            uint32_t left = column * 16, right = left + 16 < width ? left + 16 : width;
            uint32_t bottom = top + 16 < height ? top + 16 : height, sum = 0;
            for (uint32_t y = top; y < bottom; y++) {
                const uint32_t *row = pixels + (size_t)y * width;
                uint32_t line = 0;
                for (uint32_t x = left; x < right; x++) line += row[x] * (2 * (x - left) + 1);
                sum = sum * 0x9e3779b1u + line;
            }
            changed += *sums != sum;
            *sums++ = sum;
        }
    }
    return changed;
}

// Compare full pixels, not damage rectangles (which often include unchanged
// padding). The retained encoder must never see a crop as its next frame.
int frame_diff(const char *path, const uint32_t *pixels, const uint32_t *old,
               uint32_t w, uint32_t h, uint32_t box[4]) {
    uint32_t left = w, top = h, right = 0, bottom = 0, changed = 0;
    for (uint32_t y = 0; y < h; y++) {
        const uint32_t *row = pixels + y*w, *prev = old + y*w;
        if (!memcmp(row, prev, w * sizeof *row)) continue;
        if (top == h) top = y;
        bottom = y+1;
        for (uint32_t x = 0; x < w; x++) {
            if (row[x] == prev[x]) continue;
            if (left > x) left = x;
            if (right <= x) right = x+1;
            changed++;
        }
    }
    if (!changed) return 0;
    box[0] = left; box[1] = top; box[2] = right-left; box[3] = bottom-top;
    uint32_t *crop = malloc((size_t)box[2] * box[3] * sizeof *crop);
    if (!crop) return -1;
    for (uint32_t y = top; y < bottom; y++)
        memcpy(crop + (y-top)*box[2], pixels + y*w + left, box[2] * sizeof *crop);
    struct png *encoder = png_new();
    int failed = !encoder || png_write(encoder, path, (uint8_t *)crop, box[2], box[3], 0, box[3]);
    if (encoder) png_free(encoder);
    free(crop);
    return failed ? -1 : (int)changed;
}
