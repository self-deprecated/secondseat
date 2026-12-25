// A retained frame, shared by the native ingress and niri.py, which declares the same layout.
#pragma once
#include <pthread.h>
#include <stddef.h>
#include <stdint.h>

struct png;

struct slot {
    _Atomic int64_t target;    // window id, 0 for the active output, -1 for anything else
    void *png;
    uint8_t *rgba;
    char path[64];     // of the memfd behind rgba, as the compositor opens it
    uint32_t size[5];  // width, height, dirty row range, logical width
    uint32_t damage;   // rows changed by the last capture
    uint32_t version;  // changes whenever the pixels may have
    int32_t fd;        // connection to the compositor, or -1
    int32_t fresh;     // the compositor must write every pixel
    int32_t live;      // in use for `target`
    pthread_mutex_t lock;
    struct text_reply *text;
    int32_t guard;     // borrowed from the frame, under lock
    uint32_t guarded_version;
    double guarded_at;
};

int png_write(struct png *e, const char *path, const uint8_t *rgba, uint32_t w, uint32_t h,
              uint32_t y, uint32_t rows);

int frame_capture(int fd, const char *request, size_t n, struct png *e, const char *path, int encode,
                  const uint8_t *rgba, uint32_t frame[5], uint32_t *damage, char *reply, size_t cap);

// JSON app ID of a window (broker.c), and a complete answer to `act` (act.c). Both return 0 if they
// cannot tell, and act_answer has then done nothing.
int window_app(int64_t id, char *app, size_t cap);
int act_answer(const char *arg, const char *end, char *scratch, size_t cap, size_t *length);
int overlay_answer(const char *arg, const char *end, char *scratch, size_t cap, size_t *length);
