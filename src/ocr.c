// Reads text from pixels, without help from the application.
//
// Terminals: a marker and the value after it on a character grid, by matching glyphs rendered at the
// terminal's own font size. Strict: an ambiguous glyph makes the value unreadable.
// Anything else: connected components, classified by shape against the installed fonts.
#include <ft2build.h>
#include FT_FREETYPE_H
#include FT_OUTLINE_H
#include <math.h>
#include <pthread.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

static inline float dot(const float *a, const float *b, uint32_t n) {
    float sum = 0;
    #pragma omp simd reduction(+:sum)
    for (uint32_t i = 0; i < n; i++) sum += a[i] * b[i];
    return sum;
}

static inline int luma(const uint8_t *p) {
    return (77 * p[0] + 150 * p[1] + 29 * p[2]) >> 8;
}

static inline uint32_t color(const uint8_t *p) {
    uint32_t v;
    memcpy(&v, p, 4);
    return v & 0xffffff;
}

static inline int distance(uint32_t a, uint32_t b) {
    int sum = 0;
    for (int i = 0; i < 24; i += 8) sum += abs((int)(a >> i & 255) - (int)(b >> i & 255));
    return sum;
}

// --- background removal ---------------------------------------------------------------------------

struct run { uint32_t x0, x1, parent, value; };
struct region { uint32_t x0, y0, x1, y1, area, longest; };

static uint32_t find(struct run *r, uint32_t i) {
    while (r[i].parent != i) i = r[i].parent = r[r[i].parent].parent;
    return i;
}

static void join(struct run *r, uint32_t a, uint32_t b) {
    a = find(r, a), b = find(r, b);
    if (a < b) r[b].parent = a;
    else r[a].parent = b;
}

struct runs { struct run *r; uint32_t n, cap, *rows; };  // rows[y] is the first run of row y

static int add_run(struct runs *s, uint32_t x0, uint32_t x1, uint32_t value) {
    if (s->n == s->cap) {
        uint32_t cap = s->cap ? 2 * s->cap : 16384;
        struct run *r = realloc(s->r, cap * sizeof *r);
        if (!r) return -1;
        s->r = r, s->cap = cap;
    }
    s->r[s->n] = (struct run){x0, x1, s->n, value};
    s->n++;
    return 0;
}

static struct region *regions(struct runs *s, uint32_t h) {
    struct region *g = malloc((s->n + 1) * sizeof *g);
    if (!g) return NULL;
    for (uint32_t i = 0; i < s->n; i++) g[i] = (struct region){UINT32_MAX, UINT32_MAX, 0, 0, 0, 0};
    for (uint32_t y = 0; y < h; y++)
        for (uint32_t i = s->rows[y]; i < s->rows[y + 1]; i++) {
            struct run *r = &s->r[i];
            struct region *o = &g[find(s->r, i)];
            uint32_t length = r->x1 - r->x0;
            if (r->x0 < o->x0) o->x0 = r->x0;
            if (r->x1 > o->x1) o->x1 = r->x1;
            if (y < o->y0) o->y0 = y;
            o->y1 = y + 1, o->area += length;
            if (length > o->longest) o->longest = length;
        }
    return g;
}

// Contrast of each pixel with the flat surface around it, 0 to 255, for any mix of colors. Regions
// of one exact color that are too large for a glyph count as surfaces: windows, buttons, borders and
// the background of highlighted text. Returns the number of rows up to the last ink, 0 on failure.
static uint32_t flatten(const uint8_t *rgba, uint32_t w, uint32_t h, uint8_t *ink) {
    struct runs s = {.rows = malloc((h + 1) * sizeof(uint32_t))};
    struct region *g = NULL;
    uint32_t last = 0, modal = 0, largest = 0;
    if (!s.rows) goto done;
    for (uint32_t y = 0; y < h; y++) {
        const uint8_t *row = rgba + 4 * (size_t)y * w;
        s.rows[y] = s.n;
        for (uint32_t x = 0; x < w;) {
            uint32_t c = color(row + 4 * x), end = x + 1;
            // Flat backgrounds dominate a window. Skip an entire run of
            // identical pixels at a time. Alpha-only changes simply end the
            // fast part of the scan, followed by the same RGB comparison.
            while (end + 16 <= w && !memcmp(row + 4 * (end - 1), row + 4 * end, 64)) end += 16;
            while (end < w && color(row + 4 * end) == c) end++;
            if (add_run(&s, x, end, c)) goto done;
            x = end;
        }
        if (!y) continue;
        for (uint32_t a = s.rows[y - 1], b = s.rows[y]; a < s.rows[y] && b < s.n;) {
            if (s.r[a].value == s.r[b].value) join(s.r, a, b);
            if (s.r[a].x1 < s.r[b].x1) a++;
            else b++;
        }
    }
    s.rows[h] = s.n;
    if (!(g = regions(&s, h))) goto done;
    for (uint32_t i = 0; i < s.n; i++)
        if (g[i].area > largest) largest = g[i].area, modal = s.r[i].value;
    for (uint32_t y = 0; y < h; y++) {
        uint8_t *out = ink + (size_t)y * w;
        uint32_t left = UINT32_MAX, right = 0;
        uint32_t next = s.rows[y];
        for (uint32_t i = s.rows[y]; i < s.rows[y + 1]; i++) {
            struct run *r = &s.r[i];
#define SURFACE(i) ({ const struct region *o = &g[find(s.r, i)]; uint32_t bw = o->x1 - o->x0, bh = o->y1 - o->y0; \
                      o->longest >= 20 && bh >= 8 && (2 * o->longest >= 3 * bh || bh >= 60 || bw >= 60); })
            if (SURFACE(i)) {
                left = r->value;
                memset(out + r->x0, 0, r->x1 - r->x0);
                continue;
            }
            if (next <= i) {
                for (next = i + 1; next < s.rows[y + 1] && !SURFACE(next); next++);
                right = next < s.rows[y + 1] ? s.r[next].value : left;
            }
            uint32_t a = left == UINT32_MAX ? right : left, b = right;
            if (a == UINT32_MAX) a = b = modal;
            int d = distance(r->value, a), e = a == b ? d : distance(r->value, b);
            d = (d < e ? d : e) / 3;
            memset(out + r->x0, d, r->x1 - r->x0);
            if (d > 8) last = y + 1;
        }
    }
done:
    free(g);
    free(s.r);
    free(s.rows);
    return last;
}

// --- terminals ------------------------------------------------------------------------------------

enum { FIRST = '!', PRINTABLE = '~' - '!' + 1, SIZES = 96 };
static const float MIN_MARKER_SCORE = .9f;
// A cell is only accepted when its glyph matches well and clearly better than any other: an
// unreadable answer is retried or reported, a misread one would be a wrong answer.
static const float MIN_GLYPH_SCORE = .95f, MIN_GLYPH_MARGIN = .015f;

// All printable glyphs of a face at one size, the way terminals draw them.
static struct cells {
    char *font;
    double size;
    uint32_t w, h, users;
    uint64_t used;
    uint8_t *px;  // NULL if the face cannot be rendered
    float norm[PRINTABLE];
} cache[SIZES];
static pthread_mutex_t cache_lock = PTHREAD_MUTEX_INITIALIZER;

// Slight hinting, grayscale, on a fixed grid.
static uint8_t *render_cells(const char *font, double px, uint32_t *w, uint32_t *h) {
    FT_Library ft;
    FT_Face face;
    uint8_t *cells = NULL;
    if (FT_Init_FreeType(&ft)) return NULL;
    if (FT_New_Face(ft, font, 0, &face)) goto done;
    const FT_Int32 flags = FT_LOAD_RENDER | FT_LOAD_TARGET_LIGHT;
    if (FT_Set_Char_Size(face, 0, (FT_F26Dot6)(px * 64 + 0.5), 0, 0) || FT_Load_Char(face, 'M', flags)) goto done;
    int ascent = (int)((face->size->metrics.ascender + 63) >> 6);
    int descent = (int)((-face->size->metrics.descender + 63) >> 6);
    int cw = (int)((face->glyph->advance.x + 32) >> 6), ch = ascent + descent;
    if (cw <= 0 || ch <= 0 || cw > 200 || ch > 200) goto done;
    cells = calloc((size_t)(cw * ch), PRINTABLE);
    if (!cells) goto done;
    uint8_t *out = cells;
    for (int c = 0; c < PRINTABLE; c++, out += cw * ch) {
        if (FT_Load_Char(face, (FT_ULong)(FIRST + c), flags)) { free(cells); cells = NULL; break; }
        FT_GlyphSlot g = face->glyph;
        for (int y = 0; y < (int)g->bitmap.rows; y++)
            for (int x = 0; x < (int)g->bitmap.width; x++) {
                int cx = x + g->bitmap_left, cy = y + ascent - g->bitmap_top;
                if (cx >= 0 && cx < cw && cy >= 0 && cy < ch)
                    out[cy * cw + cx] = g->bitmap.buffer[y * g->bitmap.pitch + x];
            }
    }
    *w = (uint32_t)cw, *h = (uint32_t)ch;
done:
    FT_Done_FreeType(ft);
    return cells;
}

static void release_cells(struct cells *c) {
    pthread_mutex_lock(&cache_lock);
    c->users--;
    pthread_mutex_unlock(&cache_lock);
}

static struct cells *get_cells(const char *font, double size) {
    static uint64_t clock;
    struct cells *found = NULL, *oldest = NULL;
    pthread_mutex_lock(&cache_lock);
    for (int i = 0; i < SIZES && !found; i++) {
        struct cells *c = &cache[i];
        if (c->font && c->size == size && !strcmp(c->font, font)) found = c;
        else if (!c->users && (!oldest || c->used < oldest->used)) oldest = c;
    }
    if (!found && oldest) {
        free(oldest->font);
        free(oldest->px);
        *oldest = (struct cells){.font = strdup(font), .size = size};
        if (oldest->font) found = oldest, found->px = render_cells(font, size, &found->w, &found->h);
        if (found && found->px)
            for (uint32_t g = 0, n = found->w * found->h; g < PRINTABLE; g++) {
                float sum = 0;
                for (uint32_t i = 0; i < n; i++) sum += (float)found->px[g * n + i] * (float)found->px[g * n + i];
                found->norm[g] = sum > 0 ? 1 / sqrtf(sum) : 0;
            }
    }
    if (found) found->used = ++clock, found->users++;
    pthread_mutex_unlock(&cache_lock);
    if (found && !found->px) release_cells(found), found = NULL;
    return found;
}

struct image { float *px; uint32_t w, h; };

// Contrast against the modal background. Sample the histogram on a grid, then do a single full-size
// pass with no temporaries. Rows below the last ink are dropped, except for a margin.
static uint32_t plain_contrast(const uint8_t *rgba, uint32_t w, uint32_t h, float *image) {
    uint32_t hist[256] = {0}, background = 0;
    for (uint32_t y = 0; y < h; y += 5)
        for (uint32_t x = 0; x < w; x += 7)
            hist[luma(rgba + 4 * (y * w + x))]++;
    for (uint32_t i = 1; i < 256; i++)
        if (hist[i] > hist[background]) background = i;
    uint32_t last = 0;
    float peak = 1;
    for (uint32_t y = 0; y < h; y++) {
        int row_peak = 0;
        for (uint32_t x = 0; x < w; x++, rgba += 4) {
            int v = luma(rgba) - (int)background;
            if (v < 0) v = -v;
            if (v > row_peak) row_peak = v;
            image[y * w + x] = (float)v;
        }
        if (row_peak > peak) peak = row_peak;
        if (row_peak) last = y + 1;
    }
    if (last == 0) return 0;
    uint32_t rows = last + 64 < h ? last + 64 : h;
    float inv = 1.f / peak;
    for (uint32_t i = 0; i < rows * w; i++) image[i] *= inv;
    return rows;
}

// The same for colored and highlighted text: against the local background, and relative to the
// strongest contrast of the line.
static uint32_t local_contrast(const uint8_t *rgba, uint32_t w, uint32_t h, float *image) {
    uint8_t *ink = malloc((size_t)w * h);
    if (!ink) return 0;
    uint32_t last = flatten(rgba, w, h, ink), rows = !last ? 0 : last + 64 < h ? last + 64 : h;
    for (uint32_t y = 0, end; y < rows; y = end) {
        int peak = 0;
        for (end = y; end < rows; end++) {
            int row_peak = 0;
            for (uint32_t x = 0; x < w; x++)
                if (ink[(size_t)end * w + x] > row_peak) row_peak = ink[(size_t)end * w + x];
            if (row_peak > peak) peak = row_peak;
            if (row_peak <= 8) { end++; break; }  // a blank row ends the line
        }
        float inv = 1.f / (float)(peak > 24 ? peak : 24);
        for (size_t i = (size_t)y * w; i < (size_t)end * w; i++) image[i] = (float)ink[i] * inv;
    }
    free(ink);
    return rows;
}

static uint32_t first_ink(const float *row, uint32_t w) {
    for (uint32_t x = 0; x < w; x++)
        if (row[x] > .3f) return x;
    return w;
}

// A marker starts at the first ink of its line. For every vertical offset, align that edge with the
// template, independent of indentation or margins. By Cauchy-Schwarz, the dot product of the row
// lengths bounds the pixel dot product from above. Only plausible offsets need the expensive latter.
struct hits { float *score; uint32_t *x; int n, top; uint32_t rows; };  // by row of the template's top

static int find_marker(const struct image *img, const struct cells *c, const char *marker, struct hits *hits) {
    size_t length = strlen(marker);
    uint32_t w = (uint32_t)length * c->w, h = 0, top = c->h, *left = NULL;
    hits->n = 0;
    if (w > img->w || !w) return 0;
    float *tpl = malloc((size_t)w * c->h * sizeof *tpl);
    if (!tpl) return 0;
    for (uint32_t y = 0; y < c->h; y++) {
        int any = 0;
        for (size_t i = 0; i < length; i++)
            for (uint32_t x = 0; x < c->w; x++) {
                uint8_t v = c->px[(size_t)(marker[i] - FIRST) * c->w * c->h + y * c->w + x];
                tpl[y * w + i * c->w + x] = (float)v / 255;
                any |= v;
            }
        if (any && top == c->h) top = y;
        if (any) h = y + 1;
    }
    if (top >= h || img->h < h - top) goto done;
    h -= top;
    const float *model_px = tpl + (size_t)top * w;
    if (!(left = malloc(img->h * sizeof *left))) goto done;
    for (uint32_t y = 0; y < img->h; y++) left[y] = first_ink(img->px + (size_t)y * img->w, img->w);
    float model[200], rows[200], energy = 0;  // cells are at most this high
    uint32_t margin = w;
    for (uint32_t y = 0; y < h; y++) {
        uint32_t x = first_ink(model_px + y * w, w);
        if (x < margin) margin = x;
        float e = dot(model_px + y * w, model_px + y * w, w);
        model[y] = sqrtf(e);
        energy += e;
    }
    hits->rows = img->h - h + 1, hits->top = (int)top;
    memset(hits->score, 0, hits->rows * sizeof *hits->score);
    for (uint32_t y = 0; y < hits->rows; y++) {
        uint32_t edge = img->w;
        for (uint32_t j = 0; j < h; j++)
            if (left[y + j] < edge) edge = left[y + j];
        if (edge == img->w) continue;
        // Allow one antialiased edge pixel to cross the contrast threshold.
        int guess = (int)edge - (int)margin;
        for (int x = guess - 1; x <= guess + 1; x++) {
            if (x < 0 || (uint32_t)x > img->w - w) continue;
            float e = 0;
            for (uint32_t j = 0; j < h; j++) {
                const float *p = img->px + (size_t)(y + j) * img->w + x;
                float r = dot(p, p, w);
                rows[j] = sqrtf(r);
                e += r;
            }
            if (e < .30f * energy) continue;
            float norm = sqrtf(energy * e);
            if (dot(rows, model, h) < MIN_MARKER_SCORE * norm) continue;
            float corr = 0;
            for (uint32_t j = 0; j < h; j++)
                corr += dot(img->px + (size_t)(y + j) * img->w + x, model_px + j * w, w);
            if (corr > hits->score[y] * norm) hits->score[y] = corr / norm, hits->x[y] = (uint32_t)x;
        }
        if (hits->score[y] >= MIN_MARKER_SCORE) hits->n++;
    }
    hits->rows = hits->n ? hits->rows : 0;
    // Only the best of neighboring offsets counts.
    for (uint32_t y = 0; y < hits->rows; y++) {
        if (hits->score[y] < MIN_MARKER_SCORE) continue;
        for (uint32_t j = y < h / 2 ? 0 : y - h / 2; j <= y + h / 2 && j < hits->rows; j++)
            if (hits->score[j] > hits->score[y]) { hits->x[y] = UINT32_MAX; break; }
    }
done:
    free(tpl);
    free(left);
    return hits->n;
}

static float marker_score(const struct image *img, const char *font, double size, const char *marker, struct hits *hits) {
    struct cells *c = get_cells(font, size);
    float best = 0;
    if (!c) return 0;
    if (find_marker(img, c, marker, hits))
        for (uint32_t y = 0; y < hits->rows; y++)
            if (hits->score[y] >= MIN_MARKER_SCORE && hits->score[y] > best) best = hits->score[y];
    release_cells(c);
    return best;
}

// Text from (x, y) up to a double blank. Returns its length, 0 if any glyph is ambiguous.
static size_t read_cells(const struct image *img, const struct cells *c, uint32_t x, int y, char *text, size_t cap) {
    uint32_t n = c->w * c->h, blanks = 0;
    size_t used = 0;
    float cell[n];
    for (; x + c->w <= img->w && blanks < 2; x += c->w) {
        float peak = 0, body = 0, energy = 0;
        for (uint32_t j = 0; j < c->h; j++)
            for (uint32_t i = 0; i < c->w; i++) {
                int row = y + (int)j;
                float v = row < 0 || row >= (int)img->h ? 0 : img->px[(size_t)row * img->w + x + i];
                cell[j * c->w + i] = v;
                energy += v * v;
                if (v > peak) peak = v;
                if (i && v > body) body = v;
            }
        // Small fractional fonts can overhang the next cell by a single
        // antialiased column. It is not a glyph if the rest is empty.
        if (peak < .3f || (used && !blanks && peak < .6f && body < .05f)) {
            blanks++;
            continue;
        }
        float first = 0, second = 0, inv = 1 / sqrtf(energy);
        int glyph = 0;
        for (int g = 0; g < PRINTABLE; g++) {
            const uint8_t *px = c->px + (size_t)g * n;
            float sum = 0;
            #pragma omp simd reduction(+:sum)
            for (uint32_t i = 0; i < n; i++) sum += cell[i] * (float)px[i];
            sum *= c->norm[g] * inv;
            if (sum > first) second = first, first = sum, glyph = g;
            else if (sum > second) second = sum;
        }
        if (first < MIN_GLYPH_SCORE || first - second < MIN_GLYPH_MARGIN || used + blanks + 2 > cap) return 0;
        for (; blanks; blanks--) text[used++] = ' ';
        text[used++] = (char)(FIRST + glyph);
    }
    text[used] = 0;
    return used;
}

// The last line that starts with the marker.
static size_t read_line(const struct image *img, const char *font, double size, const char *marker,
                        struct hits *hits, char *text, size_t cap, int *at) {
    struct cells *c = get_cells(font, size);
    size_t length = 0;
    if (!c) return 0;
    if (find_marker(img, c, marker, hits))
        for (uint32_t i = hits->rows; i-- > 0;) {
            if (hits->score[i] < MIN_MARKER_SCORE || hits->x[i] == UINT32_MAX) continue;
            uint32_t x = hits->x[i];
            int y = (int)i - hits->top, preceded = 0;
            for (int row = y < 0 ? 0 : y; row < y + (int)c->h && row < (int)img->h; row++)
                for (uint32_t k = 0; k < x; k++) preceded |= img->px[(size_t)row * img->w + k] > .35f;
            if (preceded) continue;
            length = read_cells(img, c, x + c->w * (uint32_t)strlen(marker), y, text, cap);
            *at = y;
            break;
        }
    release_cells(c);
    return length;
}

static int by_value(const void *a, const void *b) {
    uint32_t x = *(const uint32_t *)a, y = *(const uint32_t *)b;
    return (x > y) - (x < y);
}

static double search_size(const struct image *img, const char *marker, const char *font, int quick, struct hits *hits) {
    // The block cursor commonly fills a whole line (about 1.2 em).
    // Try that estimate first, then the median ink height. Point sizes
    // at 96 dpi can land between integers with no good integer match.
    uint32_t spans[img->h / 2 + 1], n = 0, start = 0;
    int inside = 0;
    for (uint32_t y = 0; y <= img->h; y++) {
        int any = y < img->h && first_ink(img->px + (size_t)y * img->w, img->w) < img->w;
        if (any && !inside) start = y;
        if (!any && inside) spans[n++] = y - start;
        inside = any;
    }
    if (!n) return 0;
    double cursor = spans[n - 1] / 1.2, sizes[80], best = 0, coarse = 0;
    int count = 0;
    qsort(spans, n, sizeof *spans, by_value);
    double estimate = spans[n / 2] / .75;
    sizes[count++] = round(cursor);
    sizes[count++] = round(cursor * .75) * 4 / 3;
    if (!quick) {
        int from = count;
        for (int s = 8; s <= 48; s++) {
            int i = count++;
            for (; i > from && fabs(sizes[i - 1] - estimate) > fabs(s - estimate); i--) sizes[i] = sizes[i - 1];
            sizes[i] = s;
        }
        for (int s = 6; s <= 36; s++) sizes[count++] = s * 4. / 3;
    }
    for (int i = 0; i < count; i++) {
        if (sizes[i] < 8 || sizes[i] > 48) continue;
        double score = marker_score(img, font, sizes[i], marker, hits);
        if (score > .99) return sizes[i];
        if (score > best) best = score, coarse = sizes[i];
    }
    if (!best || quick) return 0;
    double size = coarse;
    for (int d = -3; d <= 3; d++) {
        double score = marker_score(img, font, coarse + d / 3., marker, hits);
        if (score > best) best = score, size = coarse + d / 3.;
    }
    return size;
}

// Reads what follows `marker` on the last line that starts with it. Tries the given faces in order, at
// `*size`, or at any size if that is 0. Returns the length, with the face's index and size; 0 if there
// is no such line, or if it cannot be read with confidence.
size_t terminal_read(const uint8_t *rgba, uint32_t w, uint32_t h, const char *marker, const char *const *fonts,
                     int count, int quick, double *size, int *face, int *row, char *text, size_t cap) {
    size_t length = 0;
    struct image img[2] = {{malloc((size_t)w * h * sizeof(float)), w, h}, {malloc((size_t)w * h * sizeof(float)), w, h}};
    struct hits hits = {.score = malloc(h * sizeof(float)), .x = malloc(h * sizeof(uint32_t))};
    if (!img[0].px || !img[1].px || !hits.score || !hits.x) goto done;
    img[0].h = plain_contrast(rgba, w, h, img[0].px);
    // Most terminals show text on a single background. Only look for others when that fails.
    for (int i = 0; i < count && !length && img[0].h; i++)
        for (int local = 0; local < 2 && !length; local++) {
            if (local && !i) img[1].h = local_contrast(rgba, w, h, img[1].px);
            if (!img[local].h) continue;
            double s = *size ? *size : search_size(&img[local], marker, fonts[i], quick, &hits);
            if (s && (length = read_line(&img[local], fonts[i], s, marker, &hits, text, cap, row))) *size = s, *face = i;
        }
done:
    free(img[0].px);
    free(img[1].px);
    free(hits.score);
    free(hits.x);
    return length;
}

// --- any text -------------------------------------------------------------------------------------

enum { N = 16, INNER = N - 2, DIM = N * N, SETS = 2, FACES = 32, MAX_PARTS = 24000, MAX_LINE = 400 };
static const uint16_t EXTRA[] = {0x2014, 0x2013, 0x2026, 0x2022};  // dashes, ellipsis, bullet
enum { GLYPHS = PRINTABLE + sizeof EXTRA / sizeof *EXTRA };
static const int SET_SIZE[SETS] = {16, 32};  // font sizes the shapes are rendered at
static const float THRESHOLD = .42f;         // of the peak contrast: what counts as part of a glyph

static uint32_t glyph_char(int g) { return g < PRINTABLE ? (uint32_t)(FIRST + g) : EXTRA[g - PRINTABLE]; }

// Shapes are stretched to the same grid, so size and position are compared separately: in em, y
// down from the baseline.
static struct face {
    int8_t shape[SETS][GLYPHS][DIM];
    struct place { float x0, y0, x1, y1, advance; } place[GLYPHS];
    uint8_t has[GLYPHS];
    float space;
    char *path;
    int index;
    FT_Face font;
} *faces[FACES];
static int face_count;
static FT_Library library;
static pthread_mutex_t reading = PTHREAD_MUTEX_INITIALIZER;  // guards everything below

// Averages the box over the inner cells of the grid, then normalizes: zero mean, unit length.
static void make_shape(const float *px, size_t stride, uint32_t w, uint32_t h, int8_t *out) {
    float columns[h * INNER], v[DIM] = {0}, mean = 0, energy = 0;
    for (uint32_t y = 0; y < h; y++)
        for (int i = 0; i < INNER; i++) {
            float from = (float)i * (float)w / INNER, to = (float)(i + 1) * (float)w / INNER, sum = 0;
            for (uint32_t x = (uint32_t)from; x < w && (float)x < to; x++) {
                float a = from > (float)x ? from : (float)x, b = to < (float)(x + 1) ? to : (float)(x + 1);
                sum += px[y * stride + x] * (b - a);
            }
            columns[y * INNER + i] = sum / (to - from);
        }
    for (int j = 0; j < INNER; j++) {
        float from = (float)j * (float)h / INNER, to = (float)(j + 1) * (float)h / INNER;
        for (uint32_t y = (uint32_t)from; y < h && (float)y < to; y++) {
            float a = from > (float)y ? from : (float)y, b = to < (float)(y + 1) ? to : (float)(y + 1);
            for (int i = 0; i < INNER; i++)
                v[(j + 1) * N + i + 1] += columns[y * INNER + i] * (b - a) / (to - from);
        }
    }
    for (int i = 0; i < DIM; i++) mean += v[i];
    mean /= DIM;
    for (int i = 0; i < DIM; i++) v[i] -= mean, energy += v[i] * v[i];
    float scale = energy > 0 ? 400 / sqrtf(energy) : 0;
    for (int i = 0; i < DIM; i++) {
        float x = v[i] * scale;
        out[i] = (int8_t)lrintf(x > 127 ? 127 : x < -127 ? -127 : x);
    }
}

static float similarity(const int8_t *a, const int8_t *b) {
    int32_t sum = 0;
    #pragma omp simd reduction(+:sum)
    for (int i = 0; i < DIM; i++) sum += (int16_t)a[i] * (int16_t)b[i];
    return (float)sum / 160000;
}

// The part of a bitmap that is at least THRESHOLD, as floats. Returns 0 if there is none.
static int glyph_box(const FT_Bitmap *b, float *px, uint32_t box[4]) {
    box[0] = box[1] = UINT32_MAX, box[2] = box[3] = 0;
    for (uint32_t y = 0; y < b->rows; y++)
        for (uint32_t x = 0; x < b->width; x++) {
            float v = (float)b->buffer[(int)y * b->pitch + (int)x] / 255;
            px[y * b->width + x] = v;
            if (v < THRESHOLD) continue;
            if (x < box[0]) box[0] = x;
            if (y < box[1]) box[1] = y;
            if (x >= box[2]) box[2] = x + 1;
            if (y >= box[3]) box[3] = y + 1;
        }
    return box[2] > 0;
}

// Learns the shapes of one more installed font. Not to be called while text is being read.
int ocr_add_face(const char *path, int index) {
    FT_Face face = NULL;
    struct face *f = NULL;
    if (face_count == FACES || (!library && FT_Init_FreeType(&library))) return -1;
    if (FT_New_Face(library, path, index, &face)) return -1;
    if (!FT_IS_SCALABLE(face) || !(f = calloc(1, sizeof *f))) goto done;
    int known = 0;
    for (int set = -1; set < SETS; set++) {
        const int em = set < 0 ? 64 : SET_SIZE[set];
        if (FT_Set_Char_Size(face, 0, em * 64, 0, 0)) goto done;
        for (int g = 0; g < GLYPHS; g++) {
            FT_UInt id = FT_Get_Char_Index(face, glyph_char(g));
            if (!id || FT_Load_Glyph(face, id, FT_LOAD_RENDER | FT_LOAD_NO_HINTING)) continue;
            const FT_Bitmap *b = &face->glyph->bitmap;
            float *px = malloc((b->rows * b->width + 1) * sizeof *px);
            uint32_t box[4];
            if (px && glyph_box(b, px, box)) {
                if (set < 0) {
                    float x = (float)face->glyph->bitmap_left, y = -(float)face->glyph->bitmap_top;
                    f->place[g] = (struct place){(x + (float)box[0]) / 64, (y + (float)box[1]) / 64,
                                                 (x + (float)box[2]) / 64, (y + (float)box[3]) / 64,
                                                 (float)face->glyph->linearHoriAdvance / 65536 / 64};
                    f->has[g] = 1, known++;
                } else {
                    make_shape(px + box[1] * b->width + box[0], b->width, box[2] - box[0], box[3] - box[1], f->shape[set][g]);
                }
            }
            free(px);
        }
        if (set < 0) f->space = FT_Load_Char(face, ' ', FT_LOAD_NO_HINTING) ? .3f :
                                (float)face->glyph->linearHoriAdvance / 65536 / 64;
    }
    if (known >= PRINTABLE) {
        // The shape classifier needs only the tables above. Avoid pinning
        // every installed font file for the lifetime of the broker.
        if (!(f->path = strdup(path))) goto done;
        f->index = index;
        FT_Done_Face(face);
        faces[face_count++] = f;
        return 0;
    }
done:
    free(f);
    FT_Done_Face(face);
    return -1;
}

// Glyphs of a face at the size of the text, as toolkits draw them: hinted or not, and at any of four
// positions within a pixel. Rendered when first compared.
enum { VARIANTS = 8, SIZED = 20 };
struct bitmap { uint8_t *px, w, h, x0, y0, x1, y1; };  // with the box that reaches THRESHOLD
static struct sized { int face, thirds; uint64_t used; struct bitmap glyph[GLYPHS][VARIANTS]; } *sized[SIZED];

static struct sized *get_sized(int face, float scale) {
    static uint64_t clock;
    int thirds = (int)lrintf(scale * 3), oldest = 0;
    for (int i = 0; i < SIZED; i++) {
        if (sized[i] && sized[i]->face == face && sized[i]->thirds == thirds) {
            sized[i]->used = ++clock;
            return sized[i];
        }
        if (!sized[i] || (sized[oldest] && sized[i]->used < sized[oldest]->used)) oldest = i;
    }
    if (sized[oldest])
        for (int g = 0; g < GLYPHS; g++)
            for (int v = 0; v < VARIANTS; v++) free(sized[oldest]->glyph[g][v].px);
    free(sized[oldest]);
    sized[oldest] = calloc(1, sizeof **sized);
    if (sized[oldest]) sized[oldest]->face = face, sized[oldest]->thirds = thirds, sized[oldest]->used = ++clock;
    return sized[oldest];
}

static const struct bitmap *render_bitmap(struct sized *s, int g, int variant, int dx, int dy) {
    struct bitmap *b = &s->glyph[g][variant];
    if (b->px) return b->x1 ? b : NULL;
    struct face *source = faces[s->face];
    if (!source->font && FT_New_Face(library, source->path, source->index, &source->font))
        return NULL;
    FT_Face font = source->font;
    b->px = calloc(1, 1);  // also marks a glyph that cannot be rendered
    if (FT_Set_Char_Size(font, 0, (s->thirds * 64 + 1) / 3, 0, 0) ||
        FT_Load_Char(font, glyph_char(g), variant < 4 ? FT_LOAD_NO_HINTING : FT_LOAD_TARGET_LIGHT) ||
        font->glyph->format != FT_GLYPH_FORMAT_OUTLINE) return NULL;
    FT_Outline_Translate(&font->glyph->outline, dx, dy);
    if (FT_Render_Glyph(font->glyph, FT_RENDER_MODE_NORMAL)) return NULL;
    const FT_Bitmap *from = &font->glyph->bitmap;
    if (!from->rows || !from->width || from->rows > 200 || from->width > 200) return NULL;
    float *px = malloc(from->rows * from->width * sizeof *px);
    uint8_t *own = malloc(from->rows * from->width);
    uint32_t box[4];
    if (px && own && glyph_box(from, px, box)) {
        for (uint32_t y = 0; y < from->rows; y++)
            memcpy(own + y * from->width, from->buffer + (int)y * from->pitch, from->width);
        free(b->px);
        *b = (struct bitmap){own, (uint8_t)from->width, (uint8_t)from->rows,
                             (uint8_t)box[0], (uint8_t)box[1], (uint8_t)box[2], (uint8_t)box[3]};
        own = NULL;
    }
    free(px);
    free(own);
    return b->x1 ? b : NULL;
}

static const struct bitmap *get_bitmap(struct sized *s, int g, int variant) {
    return render_bitmap(s, g, variant, variant % 4 * 16, 0);
}

// A bounded, immutable set of integral sizes for the default sans and
// monospace families. The general subpixel LRU can churn independently.
static struct sized warm[40];
static int warm_count, warm_hint;

// Index the common sizes by exact ink dimensions. Store the same
// one-pixel border used by compare() so matching boxes reduce to a
// contiguous dot product. The general size cache stays independent.
enum { SIDE = 34 };
struct pattern { uint8_t *pixels; float mean, norm; uint16_t next; };
static struct pattern patterns[40][PRINTABLE * VARIANTS + 1];
static uint16_t by_size[40][SIDE][SIDE];

static void index_pattern(int face, int g, int v, struct bitmap *m) {
    if (!m->x1) return;
    int w = m->x1 - m->x0 + 2, h = m->y1 - m->y0 + 2;
    if (w >= SIDE || h >= SIDE) return;
    uint8_t *pixels = calloc((size_t)w * h, 1);
    if (!pixels) return;
    float sum = 0, squares = 0;
    for (int j = 0; j < h; j++) {
        int y = j + m->y0 - 1;
        if (y < 0 || y >= m->h) continue;
        for (int i = 0; i < w; i++) {
            int x = i + m->x0 - 1;
            if (x < 0 || x >= m->w) continue;
            float p = pixels[j*w+i] = m->px[y*m->w+x];
            sum += p;
            squares += p*p;
        }
    }
    // The tolerant matcher also reads these immutable glyphs. Share the
    // padded copy if it contains the entire FreeType bitmap, including
    // faint antialiasing outside the threshold box. Its origin simply
    // moves to (1, 1). Keep the original when padding would crop it.
    if (m->x0 <= 1 && m->y0 <= 1 && m->x1 + 1 >= m->w && m->y1 + 1 >= m->h) {
        free(m->px);
        *m = (struct bitmap){pixels, w, h, 1, 1, w - 1, h - 1};
    }
    uint16_t index = 1 + g * VARIANTS + v;
    uint16_t *head = &by_size[face][w][h];
    float mean = sum / (float)(w*h);
    patterns[face][index] = (struct pattern){pixels, mean, sqrtf(fmaxf(0, squares - mean*sum)), *head};
    *head = index;
}

void ocr_warm_last_face(void) {
    if (!face_count) return;
    for (int px = 12; px <= 30 && warm_count < 40; px += 2) {
        struct sized *s = &warm[warm_count++];
        s->face = face_count - 1;
        s->thirds = px * 3;
        for (int g = 0; g < PRINTABLE; g++)
            // Centered captions may also have a half-pixel baseline.
            for (int v = 0; v < VARIANTS; v++)
                render_bitmap(s, g, v, (v & 2) * 16, (v & 1) * 32);
        // Prepend in reverse so equal scores keep the original preference.
        for (int g = PRINTABLE - 1; g >= 0; g--)
            for (int v = VARIANTS - 1; v >= 0; v--)
                index_pattern(warm_count - 1, g, v, &s->glyph[g][v]);
    }
}

struct part { int x0, y0, x1, y1, line; float peak; };  // connected ink, or a glyph made of several

struct page { const uint8_t *ink; uint32_t w, h; struct part *parts; int count; };

// Connected components of a mask of zeros and ones, including diagonal neighbors.
static struct region *components(uint32_t w, uint32_t h, const uint8_t *mask, struct runs *s) {
    s->n = 0;
    for (uint32_t y = 0; y < h; y++) {
        const uint8_t *m = mask + (size_t)y * w;
        s->rows[y] = s->n;
        for (uint32_t x = 0; x < w; x++) {
            if (!m[x]) {
                const uint8_t *p = memchr(m + x, 1, w - x);
                if (!p) break;
                x = (uint32_t)(p - m);
            }
            uint32_t end = x + 1;
            while (end < w && m[end]) end++;
            if (add_run(s, x, end, 0)) return NULL;
            x = end;
        }
        if (!y) continue;
        for (uint32_t a = s->rows[y - 1], b = s->rows[y]; a < s->rows[y] && b < s->n;) {
            if (s->r[a].x0 <= s->r[b].x1 && s->r[b].x0 <= s->r[a].x1) join(s->r, a, b); 
            if (s->r[a].x1 < s->r[b].x1) a++;
            else b++;
        }
    }
    s->rows[h] = s->n;
    return regions(s, h);
}

static int by_x(const void *a, const void *b) {
    const struct part *p = a, *q = b;
    return p->x0 != q->x0 ? p->x0 - q->x0 : p->y0 - q->y0;
}

static int find_line(int *line, int i) {
    while (line[i] != i) i = line[i] = line[line[i]];
    return i;
}

// Fills page->parts, sorted by position, with `line` the index of any other part on the same line.
static int find_parts(struct page *page) {
    const uint32_t w = page->w, h = page->h;
    const uint8_t *ink = page->ink;
    struct runs s = {.rows = malloc((h + 1) * sizeof(uint32_t))};
    uint8_t *mask = malloc((size_t)w * h), *peak = NULL;
    struct region *g = NULL;
    int *line = NULL, failed = -1;
    if (!s.rows || !mask) goto done;
    // Glyphs that touch faintly still belong to the same text, which gives its peak contrast.
    for (size_t i = 0; i < (size_t)w * h; i++) mask[i] = ink[i] > 14;
    if (!(g = components(w, h, mask, &s)) || !(peak = calloc(s.n + 1, 1))) goto done;
    for (int pass = 0; pass < 2; pass++)
        for (uint32_t y = 0; y < h; y++)
            for (uint32_t i = s.rows[y]; i < s.rows[y + 1]; i++) {
                uint8_t *p = &peak[find(s.r, i)];
                for (size_t x = (size_t)y * w + s.r[i].x0; x < (size_t)y * w + s.r[i].x1; x++) {
                    if (!pass) *p = ink[x] > *p ? ink[x] : *p;
                    else mask[x] = (float)ink[x] >= THRESHOLD * (float)*p;
                }
            }
    // Remember each part's peak by its first pixel, since the runs are about to be rebuilt.
    uint32_t coarse = s.n;
    struct run *old = malloc((coarse + 1) * sizeof *old);
    uint32_t *old_rows = malloc((h + 1) * sizeof *old_rows);
    if (!old || !old_rows) { free(old); free(old_rows); goto done; }
    memcpy(old, s.r, coarse * sizeof *old);
    memcpy(old_rows, s.rows, (h + 1) * sizeof *old_rows);
    free(g);
    g = components(w, h, mask, &s);
    for (uint32_t y = 0; g && y < h; y++)
        for (uint32_t i = s.rows[y], k = old_rows[y]; i < s.rows[y + 1]; i++) {
            if (s.r[i].parent != i) continue;  // roots are the first run of their component
            while (old[k].x1 <= s.r[i].x0) k++;
            const struct region *o = &g[i];
            uint32_t bw = o->x1 - o->x0, bh = o->y1 - o->y0;
            // The dot on a small lowercase i can be a single strong pixel
            // after fractional resampling. Retain it only above a stem.
            if (o->area == 1) {
                uint32_t x = o->x0, below = y + 2;
                while (below < h && below < y + 6 && !mask[(size_t)below*w+x]) below++;
                if (below + 4 >= h || !mask[(size_t)below*w+x] || !mask[(size_t)(below+4)*w+x]) continue;
            }
            if (bh > 96 || bw > 160 || bw > 12 * bh + 24 || page->count == MAX_PARTS) continue;
            page->parts[page->count++] = (struct part){(int)o->x0, (int)o->y0, (int)o->x1, (int)o->y1, 0,
                                                       (float)peak[find(old, k)]};
        }
    free(old);
    free(old_rows);
    if (!g) goto done;

    struct part *p = page->parts;
    int n = page->count, kept = 0;
    qsort(p, (size_t)n, sizeof *p, by_x);
    // An outline around several parts is a button or a frame, not a glyph.
    for (int i = 0; i < n; i++) {
        int inside = 0;
        for (int j = i + 1; j < n && p[j].x0 < p[i].x1 && inside < 3; j++)
            inside += p[j].x1 <= p[i].x1 && p[j].y0 >= p[i].y0 && p[j].y1 <= p[i].y1;
        if (inside < 3) p[kept++] = p[i];
    }
    page->count = n = kept;
    if (!(line = malloc(((size_t)n + 1) * sizeof *line))) goto done;
    for (int i = 0; i < n; i++) line[i] = i;
#define HEIGHT(p) ((p)->y1 - (p)->y0)
#define MIN(a, b) ((a) < (b) ? (a) : (b))
#define MAX(a, b) ((a) > (b) ? (a) : (b))
    for (int i = 0; i < n; i++)
        for (int j = i + 1; j < n && p[j].x0 - p[i].x1 < 116; j++) {
            int a = HEIGHT(&p[i]), b = HEIGHT(&p[j]), small = MIN(a, b), large = MAX(a, b);
            if (p[j].x0 - p[i].x1 > large * 6 / 5 + 3 || large > 4 * small + 12) continue;
            if (2 * (MIN(p[i].y1, p[j].y1) - MAX(p[i].y0, p[j].y0)) >= small) line[find_line(line, i)] = find_line(line, j);
        }
    // Dots and accents overlap nothing on their line. They go to the closest body below or above.
    for (int i = 0; i < n; i++) {
        int best = -1, nearest = 1 << 30;
        int from = i, to = i + 1;
        while (from > 0 && p[i].x0 - p[from - 1].x0 < 160) from--;
        while (to < n && p[to].x0 <= p[i].x1 + 2) to++;
        for (int k = from; k < to; k++) {
            int body = HEIGHT(&p[k]), gap = MAX(p[k].y0 - p[i].y1, p[i].y0 - p[k].y1);
            int limit = p[i].y0 > p[k].y0 ? body / 4 + 1 : body * 2 / 5;  // less for the dot of an exclamation mark
            // An underscore sits below the baseline and between glyphs.
            // At high DPI its side bearing can exceed the two-pixel dot tolerance.
            int reach = p[i].x1 - p[i].x0 > 3 * HEIGHT(&p[i]) ? MAX(2, body / 4) : 2;
            if (body < 2 * HEIGHT(&p[i]) || p[k].x1 < p[i].x0 - reach || gap < 0 || gap > limit) continue;
            if (gap < nearest) nearest = gap, best = k;
        }
        if (best < 0) continue;
        int root = find_line(line, i);
        // Only one that is not yet part of a line of its own.
        int alone = 1;
        for (int j = MAX(0, i - 40); j < MIN(n, i + 40) && alone; j++) alone = j == i || find_line(line, j) != root;
        if (alone) line[root] = find_line(line, best);
    }
    for (int i = 0; i < n; i++) p[i].line = find_line(line, i);
    failed = 0;
done:
    free(line);
    free(g);
    free(peak);
    free(mask);
    free(s.r);
    free(s.rows);
    return failed;
}

// One line: its glyphs, and how they compare with every shape of one face.
// `core` is the largest part of each box.
struct text { struct part box[MAX_LINE], core[MAX_LINE]; int8_t shape[MAX_LINE][DIM]; int n, set; };
struct fit { float scale, base, score; };

// Results for boxes seen before. Text repeats its glyphs, and frames repeat their text.
enum { MEMOS = 4096 };
static struct memo { uint64_t key; float score; int glyph; } memos[MEMOS];
// Glyphs still to be identified in this frame before only the cheapest attempts are made. A screen
// full of text takes a few thousand. Photos and noise would otherwise be searched for seconds.
static int budget;
// The fonts found in this frame, the latest first, and how well they reproduced their first line.
static struct used { int face; float score, worst; } used[FACES];
static int used_count;

static void crop(const struct page *page, const struct part *b, int8_t *shape) {
    uint32_t w = (uint32_t)(b->x1 - b->x0), h = (uint32_t)(b->y1 - b->y0);
    float px[w * h], inv = 1 / b->peak;
    for (uint32_t y = 0; y < h; y++)
        for (uint32_t x = 0; x < w; x++) {
            float v = (float)page->ink[(size_t)(b->y0 + (int)y) * page->w + (size_t)b->x0 + x] * inv;
            px[y * w + x] = v > 1 ? 1 : v;
        }
    make_shape(px, w, w, h, shape);
}

// How far the box is from where the glyph should be, as a penalty on the similarity.
static float misfit(const struct part *b, const struct place *m, float scale, float base) {
    float top = fabsf((float)b->y0 - base - scale * m->y0), bottom = fabsf((float)b->y1 - base - scale * m->y1);
    float width = fabsf((float)(b->x1 - b->x0) - scale * (m->x1 - m->x0));
    float slack = .6f + .02f * scale, unit = 12 / (scale + 4);
#define OVER(v) ((v) > slack ? ((v) - slack) * unit : 0)
    return .07f * (OVER(top) + OVER(bottom) + OVER(width));
}

static int best_glyph(const struct face *f, int set, const int8_t *shape, const struct part *b,
                      const struct fit *fit, float *score) {
    int best = 0;
    float first = -9;
    for (int g = 0; g < GLYPHS; g++) {
        if (!f->has[g]) continue;
        float penalty = misfit(b, &f->place[g], fit->scale, fit->base);
        if (penalty > .6f) continue;
        float v = similarity(shape, f->shape[set][g]) - penalty;
        if (v > first) first = v, best = g;
    }
    *score = first;
    return best;
}

// Compares the pixels of a box with a glyph rendered at that size, corner to corner.
static float compare(const struct page *page, const struct part *b, const struct bitmap *g) {
    int gw = g->x1 - g->x0, gh = g->y1 - g->y0, w = b->x1 - b->x0, h = b->y1 - b->y0;
    float best = 0, inv = 255 / b->peak;
    if (abs(gw - w) > 2 || abs(gh - h) > 2) return 0;
    for (int corner = 0; corner < 2; corner++) {
        // Where the glyph's first pixel falls, for equal top left or bottom right corners.
        int x = corner ? b->x1 - g->x1 : b->x0 - g->x0, y = corner ? b->y1 - g->y1 : b->y0 - g->y0;
        if (corner && gw == w && gh == h) break;
        int x0 = MAX(0, MIN(b->x0, x + g->x0) - 1), x1 = MIN((int)page->w, MAX(b->x1, x + g->x1) + 1);
        int y0 = MAX(0, MIN(b->y0, y + g->y0) - 1), y1 = MIN((int)page->h, MAX(b->y1, y + g->y1) + 1);
        float sa = 0, sb = 0, saa = 0, sbb = 0, sab = 0;
        for (int row = y0; row < y1; row++) {
            const uint8_t *ink = page->ink + (size_t)row * page->w;
            const uint8_t *px = row >= y && row < y + g->h ? g->px + (row - y) * g->w : NULL;
            for (int col = x0; col < x1; col++) {
                float u = (float)ink[col] * inv, v = px && col >= x && col < x + g->w ? (float)px[col - x] : 0;
                if (u > 255) u = 255;
                sa += u, sb += v, saa += u * u, sbb += v * v, sab += u * v;
            }
        }
        float n = (float)((x1 - x0) * (y1 - y0)), va = saa - sa * sa / n, vb = sbb - sb * sb / n;
        float score = va > 0 && vb > 0 ? (sab - sa * sb / n) / sqrtf(va * vb) : 0;
        if (score > best) best = score;
    }
    return best;
}

// The glyph for one box of a line whose face, size and baseline are known. The coarse shapes only
// choose which glyphs to compare pixel by pixel.
static int identify(const struct page *page, int face, int set, const struct fit *fit, const struct part *b, float *score) {
    enum { CANDIDATES = 7 };
    const struct face *f = faces[face];
    // The same pixels at the same height mean the same glyph.
    uint32_t w = (uint32_t)(b->x1 - b->x0), h = (uint32_t)(b->y1 - b->y0);
    struct sized *s = get_sized(face, fit->scale);
    uint64_t key = 14695981039346656037u;
#define MIX(v) (key = (key ^ (uint64_t)(v)) * 1099511628211u, key ^= key >> 29)
    MIX(face * 1000 + (s ? s->thirds : 0)), MIX(w), MIX(h), MIX(lrintf(2 * ((float)b->y1 - fit->base)) + 1000);
    for (int y = b->y0; y < b->y1; y++)
        for (int x = b->x0; x < b->x1; x += 8) {
            uint64_t v = 0;
            memcpy(&v, page->ink + (size_t)y * page->w + (size_t)x, (size_t)MIN(8, b->x1 - x));
            MIX(v);
        }
    struct memo *memo = &memos[key % MEMOS];
    if (memo->key == key) {
        *score = memo->score;
        return memo->glyph;
    }
    budget--;
    int8_t shape[DIM];
    crop(page, b, shape);
    int top[CANDIDATES], n = 0;
    float rank[CANDIDATES], best = -9;
    for (int g = 0; g < GLYPHS; g++) {
        if (!f->has[g]) continue;
        float penalty = misfit(b, &f->place[g], fit->scale, fit->base);
        if (penalty > .6f) continue;
        float v = similarity(shape, f->shape[set][g]) - penalty;
        // A one-pixel difference in a narrow stem can dominate the
        // normalized shape. Keep straight stems in the raster shortlist.
        if (w * 4 <= h && strchr("Ili!", (int)glyph_char(g)))
            v = fmaxf(v, .80f - penalty);
        if (n == CANDIDATES && v <= rank[n - 1]) continue;
        int i = n < CANDIDATES ? n++ : n - 1;
        for (; i > 0 && rank[i - 1] < v; i--) rank[i] = rank[i - 1], top[i] = top[i - 1];
        rank[i] = v, top[i] = g;
    }
    int glyph = 0;
    for (int i = 0; i < n && s; i++) {
        if (rank[i] < rank[0] - .35f && best > .8f) break;
        float exact = 0;
        for (int v = 0; v < VARIANTS; v++) {
            const struct bitmap *m = get_bitmap(s, top[i], v);
            float c = m ? compare(page, b, m) : 0;
            if (c > exact) exact = c;
        }
        exact -= .5f * misfit(b, &f->place[top[i]], fit->scale, fit->base);
        // Hinting or an intermediate resample can move opposite edges
        // independently. Blend in shape evidence when no raster fits.
        if (exact < .96f) exact += .32f * (rank[i] - exact);
        if (exact > best) best = exact, glyph = top[i];
    }
    *memo = (struct memo){key, best, glyph};
    *score = best;
    return glyph;
}

// The size and baseline at which this face explains the line best.
static struct fit fit_face(const struct text *t, const struct face *f) {
    enum { SAMPLE = 14, TOP = 3 };
    int sample[SAMPLE], n = 0;
    static __thread float same[SAMPLE][GLYPHS];
    struct fit best = {0, 0, -9};
    int step = MAX(1, t->n / SAMPLE);
    for (int i = 0; i < t->n && n < SAMPLE; i += step)
        if (HEIGHT(&t->box[i]) >= 4) sample[n++] = i;
    for (int i = 0; i < n; i++)
        for (int g = 0; g < GLYPHS; g++)
            same[i][g] = f->has[g] ? similarity(t->shape[sample[i]], f->shape[t->set][g]) : -9;
    for (int i = 0; i < n; i++) {
        const struct part *b = &t->box[sample[i]];
        int tried[TOP + 1];
        for (int k = 0; k < TOP; k++) {
            int g = -1;
            for (int c = 0; c < GLYPHS; c++) {
                int seen = 0;
                for (int q = 0; q < k; q++) seen |= tried[q] == c;
                if (!seen && f->has[c] && f->place[c].y1 - f->place[c].y0 > .3f && (g < 0 || same[i][c] > same[i][g])) g = c;
            }
            tried[k] = g;
            if (g < 0 || same[i][g] < .6f) break;
            const struct place *m = &f->place[g];
            struct fit fit = {.scale = (float)HEIGHT(b) / (m->y1 - m->y0)};
            fit.base = (float)b->y1 - fit.scale * m->y1;
            if (fit.scale < 7 || fit.scale > 110) continue;
            for (int j = 0; j < n; j++) {
                float top = -.5f;
                for (int c = 0; c < GLYPHS; c++)
                    if (same[j][c] > top) {
                        float v = same[j][c] - misfit(&t->box[sample[j]], &f->place[c], fit.scale, fit.base);
                        if (v > top) top = v;
                    }
                fit.score += top;
            }
            fit.score /= (float)n;
            if (fit.score > best.score) best = fit;
        }
    }
    // Pixels round the heights of a single glyph. Average over the line.
    if (best.score > 0) {
        float sum = 0, count = 0, weight = 0, bases = 0;
        for (int i = 0; i < n; i++) {
            float score;
            int g = best_glyph(f, t->set, t->shape[sample[i]], &t->box[sample[i]], &best, &score);
            float height = f->place[g].y1 - f->place[g].y0;
            if (score < .75f || height < .3f) continue;
            sum += (float)HEIGHT(&t->box[sample[i]]), count += height;
        }
        float scale = count ? sum / count : best.scale;
        for (int i = 0; i < n; i++) {
            float score;
            int g = best_glyph(f, t->set, t->shape[sample[i]], &t->box[sample[i]], &best, &score);
            if (score < .75f) continue;
            bases += (float)t->box[sample[i]].y1 - scale * f->place[g].y1, weight++;
        }
        if (weight) best.scale = scale, best.base = bases / weight;
        // Hinting changes vertical metrics disproportionately at fractional
        // output scales. Include the observed ink widths of broad glyphs.
        float widths = 0, expected = 0;
        for (int i = 0; i < n; i++) {
            float score;
            const struct part *b = &t->box[sample[i]];
            int g = best_glyph(f, t->set, t->shape[sample[i]], b, &best, &score);
            float width = f->place[g].x1 - f->place[g].x0;
            if (score < .73f || width < .33f) continue;
            widths += b->x1 - b->x0;
            expected += width;
        }
        if (expected > 1) best.scale = (sum + widths * 1.5f) / (count + expected * 1.5f);
    }
    return best;
}

struct glyph { uint16_t x0, y0, x1, y1, code; uint8_t score, space; uint32_t line; };
struct output { struct glyph *out; int n, cap; uint32_t line; float previous; };

static void emit(struct output *o, const struct face *f, const struct fit *fit, const struct part *b, int g, float score) {
    if (o->n == o->cap) return;
    const struct place *m = &f->place[g];
    // Where the pen was for this glyph, against where the previous one left it.
    float origin = (float)(b->x0 + b->x1) / 2 - fit->scale * (m->x0 + m->x1) / 2;
    int space = o->previous > -1e6f && origin - o->previous > .5f * fit->scale * f->space;
    o->previous = origin + fit->scale * m->advance;
    score = score < 0 ? 0 : score > 1 ? 1 : score;
    o->out[o->n++] = (struct glyph){(uint16_t)b->x0, (uint16_t)b->y0, (uint16_t)b->x1, (uint16_t)b->y1,
                                    (uint16_t)glyph_char(g), (uint8_t)(score * 255), (uint8_t)space, o->line};
}

// Shrinks a box to its ink. Returns 0 if there is none.
static int tighten(const struct page *page, struct part *b) {
    struct part t = {b->x1, b->y1, b->x0, b->y0, b->line, b->peak};
    for (int y = b->y0; y < b->y1; y++)
        for (int x = b->x0; x < b->x1; x++)
            if (page->ink[(size_t)y * page->w + (size_t)x] >= THRESHOLD * b->peak) {
                t.x0 = MIN(t.x0, x), t.x1 = MAX(t.x1, x + 1);
                t.y0 = MIN(t.y0, y), t.y1 = MAX(t.y1, y + 1);
            }
    *b = t;
    return t.x1 > t.x0;
}

// Glyphs that touch form one box. Splits it where that explains it better.
enum { PIECES = 9 };
struct piece { struct part box; int glyph; float score; };

static int split(const struct page *page, int face, int set, const struct fit *fit, struct part box,
                 int depth, struct piece *out) {
    out[0].box = box;
    out[0].glyph = identify(page, face, set, fit, &box, &out[0].score);
    int width = box.x1 - box.x0, height = HEIGHT(&box), count = 1;
    if (out[0].score >= .8f || !depth || budget < 0 || (float)width < .45f * fit->scale) return 1;
    // Hyphens in a row can touch without any seam.
    const struct place *hyphen = &faces[face]->place['-' - FIRST];
    int hyphens = (int)lrintf((float)width / (hyphen->advance * fit->scale));
    struct part one = box;
    one.x1 = one.x0 + (int)lrintf((hyphen->x1 - hyphen->x0) * fit->scale);
    if (hyphens > 1 && hyphens <= 8 && 5 * height < width && misfit(&one, hyphen, fit->scale, fit->base) < .1f) {
        for (int i = 0; i < hyphens; i++) {
            out[i] = (struct piece){box, '-' - FIRST, .8f};
            out[i].box.x0 = box.x0 + width * i / hyphens, out[i].box.x1 = box.x0 + width * (i + 1) / hyphens;
        }
        return hyphens;
    }
    float best = out[0].score, columns[width];
    for (int x = 0; x < width; x++) {
        columns[x] = 0;
        for (int y = box.y0; y < box.y1; y++) columns[x] += page->ink[(size_t)y * page->w + (size_t)(box.x0 + x)];
    }
    for (int x = 2; x < width - 2; x++) {
        if (columns[x] > columns[x - 1] || columns[x] > columns[x + 1]) continue;
        // The faint column itself goes to neither side, or to the left one.
        for (int skip = 0; skip < 2; skip++) {
            struct part left = box, right = box;
            left.x1 = box.x0 + x + 1 - skip, right.x0 = box.x0 + x + 1;
            if (!tighten(page, &left) || !tighten(page, &right)) continue;
            struct piece first, rest[PIECES];
            split(page, face, set, fit, left, 0, &first);
            if (first.score <= best || first.score < .6f) continue;
            int n = split(page, face, set, fit, right, depth - 1, rest);
            float worst = first.score;
            for (int i = 0; i < n; i++) worst = MIN(worst, rest[i].score);
            if (n == PIECES || worst <= best + .03f) continue;
            best = worst, count = n + 1, out[0] = first;
            memcpy(out + 1, rest, (size_t)n * sizeof *rest);
        }
    }
    // A projecting cap can share columns with the top of a lowercase
    // letter. There is no vertical seam through a tightly kerned pair.
    // Fit the left box through its full cap, then start the second box
    // at the x-height. Only accept two convincing glyphs on this baseline.
    if (best < .83f && width > .8f * fit->scale && height > .72f * fit->scale &&
        width < 1.8f * fit->scale && budget > 0) {
        const struct face *font = faces[face];
        int row = (int)lrintf(fit->base + fit->scale * font->place['x' - FIRST].y0);
        if (row > box.y0 && row < box.y1) {
            for (int x = box.x0 + width / 3; x < box.x1 - width / 4; x++) {
                struct part left = box, right = box;
                left.x1 = x;
                right.x0 = x - (int)ceilf(.14f * fit->scale);
                right.y0 = row;
                if (right.x0 < box.x0 || !tighten(page, &right)) continue;
                left.y1 = MIN(left.y1, (int)lrintf(fit->base));
                if (!tighten(page, &left)) continue;
                struct piece a = {.box = left}, b = {.box = right};
                a.glyph = identify(page, face, set, fit, &left, &a.score);
                if (a.score < .7f || a.score <= best) continue;
                b.glyph = identify(page, face, set, fit, &right, &b.score);
                float worst = MIN(a.score, b.score);
                if (worst > best + .02f && worst > .68f) {
                    out[0] = a, out[1] = b, count = 2, best = worst;
                }
            }
        }
    }
    return count;
}

// How well the face reproduces the pixels of the line. The average can hide a glyph that it has not
// got, so `worst` is the score of the least similar one.
static float verify(const struct page *page, const struct text *t, int face, const struct fit *fit, float *worst) {
    int step = MAX(1, t->n / 12), n = 0;
    float sum = 0, pen = 0;
    const struct face *f = faces[face];
    *worst = 1;
    for (int i = 0; i < t->n; i += step, n++) {
        float score;
        const struct part *b = &t->box[i];
        int g = identify(page, face, t->set, fit, b, &score);
        // Similar outlines can have very different side bearings. A face
        // must also fit the observed advances, modulo spaces and kerning.
        const struct place *m = &f->place[g];
        float x = .5f * (b->x0 + b->x1 - fit->scale * (m->x0 + m->x1));
        if (i && step == 1) {
            float gap = x - pen, space = f->space * fit->scale;
            if (space > 1 && gap > space / 2) gap -= roundf(gap / space) * space;
            score -= fminf(.18f, .045f * fmaxf(0, fabsf(gap) - .8f));
        }
        pen = x + fit->scale * m->advance;
        sum += score < 0 ? 0 : score;
        *worst = MIN(*worst, score);
    }
    return sum / (float)n;
}

// Rounded to what identify() tells apart, so that its cached results do not depend on their history.
static struct fit try_face(const struct page *page, const struct text *t, int face, struct fit fit, float *worst) {
    *worst = 0;
    if (fit.score < .6f) return (struct fit){0, 0, -9};
    fit.scale = (float)lrintf(fit.scale * 3) / 3, fit.base = (float)lrintf(fit.base * 2) / 2;
    fit.score = verify(page, t, face, &fit, worst);
    return fit;
}

static int is_upper(uint32_t c) { return c >= 'A' && c <= 'Z'; }
static int is_lower(uint32_t c) { return c >= 'a' && c <= 'z'; }

// A capital i and a small L are the same bar in most sans-serif fonts. Decide by the neighbors.
static void settle_bars(struct glyph *g, int n) {
    for (int i = 0; i < n; i++) {
        if (g[i].code != 'I' && g[i].code != 'l' && g[i].code != '|') continue;
        uint32_t before = i && !g[i].space ? g[i - 1].code : 0, after = i + 1 < n && !g[i + 1].space ? g[i + 1].code : 0;
        if (is_lower(after))
            g[i].code = is_upper(before) || is_lower(before) || strchr("aeiou", (int)after) ? 'l' : 'I';
        else if (is_lower(before)) g[i].code = 'l';
        else if (is_upper(before) || is_upper(after)) g[i].code = 'I';
    }
}

// Look for a whole line in the common UI glyphs. Require one font and
// size for every character, with close pixel matches even at the weakest
// position. A miss leaves the full shape/outline search unchanged.
static void match_pattern(const struct page *page, const struct part *b, int face,
                          int w, int h, int *code, float *best) {
    uint16_t index = by_size[face][w][h];
    if (!index) return;
    float sample[SIDE * SIDE], sum = 0, squares = 0, scale = 255 / b->peak;
    for (int y = 0; y < h; y++) {
        const uint8_t *row = page->ink + (size_t)(b->y0 - 1 + y) * page->w + b->x0 - 1;
        #pragma omp simd reduction(+:sum,squares)
        for (int x = 0; x < w; x++) {
            float p = sample[y*w+x] = MIN(255.f, row[x] * scale);
            sum += p;
            squares += p*p;
        }
    }
    int n = w*h;
    float norm = sqrtf(fmaxf(0, squares - sum*sum/(float)n));
    while (index) {
        const struct pattern *p = &patterns[face][index];
        float product = 0;
        #pragma omp simd reduction(+:product)
        for (int i = 0; i < n; i++) product += sample[i] * p->pixels[i];
        if (norm > 0 && p->norm > 0) {
            float score = (product - sum*p->mean) / (norm*p->norm);
            if (score > *best) *best = fminf(score, 1), *code = (index - 1) / VARIANTS;
        }
        index = p->next;
    }
}

static int familiar_line(const struct page *page, const struct text *t, struct output *o) {
    if (t->n < 4 || t->n > 96) return 0;
    int first = 0;
    for (int j = 1; j < t->n; j++)
        if (HEIGHT(&t->box[j]) > HEIGHT(&t->box[first])) first = j;
    int height = HEIGHT(&t->box[first]);
    if (height < 8 || height > 32) return 0;
    for (int rank = 0; rank < warm_count; rank++) {
        int i = (warm_hint + rank) % warm_count;
        struct sized *s = &warm[i];
        float px = (float)s->thirds / 3;
        if (height < px * .45f || height > px * 1.15f) continue;
        const struct face *f = faces[s->face];
        float total = 0, scores[96], baseline = 0;
        int codes[96], matched = 0, joined = -1;
        for (int k = 0; k < t->n; k++) {
            int j = (first + k) % t->n;
            const struct part *b = &t->box[j];
            float best = 0;
            int code = 0;
            // Antialiasing can move one edge of the thresholded box by
            // a pixel. Only widen the search for an otherwise convincing line.
            int w = b->x1 - b->x0 + 2, h = HEIGHT(b) + 2;
            int indexed = w < SIDE && h < SIDE && b->x0 > 0 && b->y0 > 0 &&
                          b->x1 < (int)page->w && b->y1 < (int)page->h;
            if (indexed) match_pattern(page, b, i, w, h, &code, &best);
            for (int tolerance = indexed; tolerance <= (k > 0) && best < .985f; tolerance++) {
                for (int g = 0; g < PRINTABLE; g++) {
                    for (int v = 0; v < VARIANTS; v++) {
                        const struct bitmap *m = &s->glyph[g][v];
                        int dw = abs(m->x1 - m->x0 - (b->x1 - b->x0));
                        int dh = abs(m->y1 - m->y0 - HEIGHT(b));
                        if (!m->x1 || MAX(dw, dh) != tolerance) continue;
                        float score = compare(page, b, m);
                        if (score > best) best = score, code = g;
                    }
                }
            }
            if (best < .92f) {
                // A pair of touching characters can be a single component.
                // Only try to split it once the rest of the line agrees.
                if (joined >= 0 || (float)(b->x1 - b->x0) < .85f * px) break;
                joined = j;
                continue;
            }
            baseline += (float)b->y1 - px * f->place[code].y1;
            total += best;
            scores[j] = best;
            codes[j] = code;
            matched++;
        }
        if (matched + (joined >= 0) != t->n || total < .984f * (float)matched) continue;
        struct fit fit = {.scale = px, .base = roundf(2 * baseline / (float)matched) / 2};
        struct piece parts[PIECES];
        int count = 0;
        if (joined >= 0) {
            count = split(page, s->face, height > 17, &fit, t->box[joined], 3, parts);
            if (count < 2) continue;
            float worst = 1;
            for (int k = 0; k < count; k++) worst = MIN(worst, parts[k].score);
            if (worst < .90f) continue;
        }
        warm_hint = i;
        int from = o->n;
        o->previous = -1e9f;
        for (int j = 0; j < t->n; j++) {
            if (j != joined) emit(o, f, &fit, &t->box[j], codes[j], scores[j]);
            else for (int k = 0; k < count; k++)
                emit(o, f, &fit, &parts[k].box, parts[k].glyph, parts[k].score);
        }
        if (f->place['I' - FIRST].x1 - f->place['I' - FIRST].x0 < .2f)
            settle_bars(o->out + from, o->n - from);
        o->line++;
        return 1;
    }
    return 0;
}

static void read_text(const struct page *page, struct text *t, struct output *o) {
    int height = 0;
    for (int i = 0; i < t->n; i++) height = MAX(height, HEIGHT(&t->box[i]));
    if (height < 5 || familiar_line(page, t, o)) return;
    t->set = height > 17;
    for (int i = 0; i < t->n; i++) crop(page, &t->box[i], t->shape[i]);
    // Most lines of a window share a font. One that won a search earlier in this frame is taken again if
    // it fits as well as it did then. Nothing carries over from other frames, so that the same pixels
    // always read the same.
    struct fit best = {0, 0, -9};
    float best_worst = 0;
    int face = -1, reused = 0;
    struct fit estimates[FACES];
    int tried[FACES] = {0};
    for (int i = 0; i < used_count && !reused; i++) {
        int f = used[i].face;
        float worst;
        estimates[f] = fit_face(t, faces[f]);
        tried[f] = 1;
        struct fit fit = try_face(page, t, f, estimates[f], &worst);
        if (fit.score <= best.score) continue;
        best = fit, best_worst = worst, face = f;
        reused = budget < 0 || (fit.score > .955f && worst > .92f) ||
                 (fit.score > .945f && worst > .83f &&
                  fit.score > used[i].score - .01f && worst > used[i].worst - .03f);
    }
    if (!reused && face_count) {
        // Rank cheap shape fits before asking FreeType to rasterize every
        // candidate at eight subpixel/hinting settings. Keep the full
        // search available for short, joined and low-confidence lines.
        int order[FACES], n = 0;
        for (int i = 0; i < face_count; i++) {
            if (tried[i]) continue;
            estimates[i] = fit_face(t, faces[i]);
            int k = n++;
            while (k && estimates[order[k - 1]].score < estimates[i].score) {
                order[k] = order[k - 1];
                k--;
            }
            order[k] = i;
        }
        for (int k = 0; k < n; k++) {
            int i = order[k];
            if (t->n >= 4 && k >= 4 && best.score > .845f && best_worst > .70f) break;
            float worst;
            struct fit fit = try_face(page, t, i, estimates[i], &worst);
            if (fit.score > best.score) best = fit, best_worst = worst, face = i;
            if (budget < 0 || (t->n >= 4 && fit.score > .965f && worst > .91f)) break;
        }
    }
    if (best.score < (t->n < 3 ? .8f : .55f)) return;  // icons and pictures
    int at = 0;
    while (at < used_count && used[at].face != face) at++;
    struct used found = at < used_count ? used[at] : (struct used){face, best.score, best_worst};
    if (at == used_count) used_count++;
    memmove(used + 1, used, (size_t)at * sizeof *used);
    used[0] = found;
    const struct face *f = faces[face];
    int from = o->n, bars = f->place['I' - FIRST].x1 - f->place['I' - FIRST].x0 < .2f;
    float total = 0;
    o->previous = -1e9f;
    for (int i = 0; i < t->n; i++) {
        struct piece pieces[PIECES];
        int count = split(page, face, t->set, &best, t->box[i], 5, pieces);
        const struct part *b = &t->box[i], *core = &t->core[i];
        if (pieces[0].score < .8f && HEIGHT(core) < HEIGHT(b)) {
            // What lies above or below may not belong to it, such as a line cut off by scrolling.
            struct piece alone[PIECES];
            int n = split(page, face, t->set, &best, *core, 5, alone);
            if (alone[0].score > pieces[0].score) memcpy(pieces, alone, sizeof pieces), count = n;
        }
        for (int k = 0; k < count; k++) {
            if (pieces[k].score < .3f) continue;
            emit(o, f, &best, &pieces[k].box, pieces[k].glyph, pieces[k].score);
            total += pieces[k].score;
        }
    }
    if (o->n == from || total / (float)(o->n - from) < .6f) {
        o->n = from;
        return;
    }
    if (bars) settle_bars(o->out + from, o->n - from);
    o->line++;
}

static int by_line(const void *a, const void *b) {
    const struct part *p = a, *q = b;
    return p->line != q->line ? p->line - q->line : by_x(a, b);
}

struct span { int from, to, y, x; };

static int by_position(const void *a, const void *b) {
    const struct span *p = a, *q = b;
    return p->y != q->y ? p->y - q->y : p->x - q->x;
}

// Removing backgrounds is independent of the font cache. The caller can
// prepare the contrast mask as soon as a compact image is available.
uint32_t ocr_mask(const uint8_t *rgba, uint32_t w, uint32_t h, uint8_t *ink) {
    return flatten(rgba, w, h, ink);
}

// Reads an ink mask line by line from the top. Returns the number of glyphs, or -1.
int ocr_read(const uint8_t *ink, uint32_t w, uint32_t h, struct glyph *out, int cap) {
    struct page page = {.w = w, .h = h, .ink = ink, .parts = malloc(MAX_PARTS * sizeof(struct part))};
    struct text *t = malloc(sizeof *t);
    struct span *spans = NULL;
    struct output o = {.out = out, .cap = cap};
    int count = 0, failed = 1;
    pthread_mutex_lock(&reading);
    budget = 8000, used_count = 0, warm_hint = 0;
    if (!page.parts || !ink || !t || w > 65535 || h > 65535) goto done;
    if (page.h && find_parts(&page)) goto done;
    struct part *p = page.parts;
    qsort(p, (size_t)page.count, sizeof *p, by_line);
    if (!(spans = malloc(((size_t)page.count + 1) * sizeof *spans))) goto done;
    for (int i = 0, j; i < page.count; i = j) {
        int y = INT32_MAX;
        for (j = i; j < page.count && p[j].line == p[i].line; j++) y = MIN(y, p[j].y0);
        spans[count++] = (struct span){i, j, y, p[i].x0};
    }
    qsort(spans, (size_t)count, sizeof *spans, by_position);
    for (int k = 0; k < count; k++) {
        t->n = 0;
        for (int i = spans[k].from; i < spans[k].to && t->n < MAX_LINE; i++) {
            struct part *last = t->n ? &t->box[t->n - 1] : NULL;
            // The dot of an i, the bars of an equals sign: above one another, not side by side.
            if (last && MIN(last->x1, p[i].x1) - MAX(last->x0, p[i].x0) >= (MIN(last->x1 - last->x0, p[i].x1 - p[i].x0) + 1) / 2) {
                if (HEIGHT(&p[i]) > HEIGHT(&t->core[t->n - 1])) t->core[t->n - 1] = p[i];
                last->x0 = MIN(last->x0, p[i].x0), last->x1 = MAX(last->x1, p[i].x1);
                last->y0 = MIN(last->y0, p[i].y0), last->y1 = MAX(last->y1, p[i].y1);
                last->peak = MAX(last->peak, p[i].peak);
            } else t->core[t->n] = p[i], t->box[t->n++] = p[i];
        }
        read_text(&page, t, &o);
    }
    failed = 0;
done:
    // Bitmap caches own their pixels. Release cold mappings between
    // calls without affecting either the warm index or glyph LRU.
    for (int i = 0; i < face_count; i++) {
        if (faces[i]->font) FT_Done_Face(faces[i]->font);
        faces[i]->font = NULL;
    }
    pthread_mutex_unlock(&reading);
    free(page.parts);
    free(t);
    free(spans);
    return failed ? -1 : o.n;
}

// A centered caption on a flat button can identify the control around it.
// Probe two parallel lines across each edge on the *same* retained image.
// Reject inconsistent edges, plain backgrounds, gradients and clipped boxes.
static int edge(const uint32_t *pixels, int width, int height, uint32_t fill,
                int x, int y, int dx, int dy, int limit) {
    for (int i = 0; i < limit; i++, x += dx, y += dy) {
        if (x < 0 || x >= width || y < 0 || y >= height) break;
        if (pixels[(size_t)y * width + x] != fill) return dx ? x : y;
    }
    return -1;
}

void ocr_control(const uint32_t *pixels, int width, int height, int box[4]) {
    int x0 = box[0], y0 = box[1], x1 = box[2], y1 = box[3];
    if (x0 < 4 || y0 < 4 || x0 >= x1 || y0 >= y1 || x1 >= width-4 || y1 >= height-4) return;
    int line = y1 - y0;
    int l = x0 - 2, t = y0 - 2, r = x1 + 1, b = y1 + 1;
    uint32_t fill = pixels[(size_t)t * width + l];
    int top = edge(pixels, width, height, fill, l, t, 0, -1, 3 * line);
    int bottom = edge(pixels, width, height, fill, l, b, 0, 1, 3 * line);
    if (top < 0 || bottom <= b || top >= t || abs((y0-top) - (bottom-y1)) > line ||
        top != edge(pixels, width, height, fill, r, t, 0, -1, 3 * line) ||
        bottom != edge(pixels, width, height, fill, r, b, 0, 1, 3 * line)) return;
    int limit = MIN(line * 24, 768);
    int left = edge(pixels, width, height, fill, l, t, -1, 0, limit);
    int right = edge(pixels, width, height, fill, r, t, 1, 0, limit);
    if (left < 0 || x0-left < 3 || right-x1 < 3 || abs((x0-left) - (right-x1)) > 3 * line ||
        left != edge(pixels, width, height, fill, l, b, -1, 0, limit) ||
        right != edge(pixels, width, height, fill, r, b, 1, 0, limit)) return;
    // edge returns the first pixel outside the fill. Boxes are half-open.
    box[0] = left + 1; box[1] = top + 1; box[2] = right; box[3] = bottom;
}
