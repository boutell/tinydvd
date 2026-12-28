#include "mpv_controller.h"
#include <mpv/stream_cb.h>
#include <stdlib.h>
#include <stdio.h>
#include <string.h>
#include <stdatomic.h>
#include <fcntl.h>
#include <unistd.h>

typedef struct {
    int      fd;
    uint64_t base_offset;
    uint64_t size;
    uint64_t pos;
} tdvd_mpv_stream_t;

static int64_t tdvd_stream_read(void *cookie, char *buf, uint64_t nbytes) {
    tdvd_mpv_stream_t *s = (tdvd_mpv_stream_t *)cookie;
    if (!s || s->pos >= s->size) return 0;
    uint64_t avail = s->size - s->pos;
    if (nbytes > avail) nbytes = avail;
    ssize_t n = pread(s->fd, buf, (size_t)nbytes, (off_t)(s->base_offset + s->pos));
    if (n <= 0) return n < 0 ? -1 : 0;
    s->pos += (uint64_t)n;
    return (int64_t)n;
}

static int64_t tdvd_stream_seek(void *cookie, int64_t offset) {
    tdvd_mpv_stream_t *s = (tdvd_mpv_stream_t *)cookie;
    if (!s || offset < 0 || (uint64_t)offset > s->size) return MPV_ERROR_GENERIC;
    s->pos = (uint64_t)offset;
    return offset;
}

static int64_t tdvd_stream_size(void *cookie) {
    tdvd_mpv_stream_t *s = (tdvd_mpv_stream_t *)cookie;
    return s ? (int64_t)s->size : MPV_ERROR_GENERIC;
}

static void tdvd_stream_close(void *cookie) {
    tdvd_mpv_stream_t *s = (tdvd_mpv_stream_t *)cookie;
    if (!s) return;
    if (s->fd >= 0) close(s->fd);
    free(s);
}

static int tdvd_stream_open(void *user_data, char *uri, mpv_stream_cb_info *info) {
    (void)user_data;
    if (!uri || !info) return MPV_ERROR_LOADING_FAILED;
    const char *p = uri;
    if (strncmp(p, "tdvd://", 7) == 0) p += 7;

    char *end1 = NULL;
    uint64_t base_offset = strtoull(p, &end1, 10);
    if (!end1 || *end1 != ':') return MPV_ERROR_LOADING_FAILED;

    char *end2 = NULL;
    uint64_t slice_size = strtoull(end1 + 1, &end2, 10);
    if (!end2 || *end2 != ':') return MPV_ERROR_LOADING_FAILED;

    const char *file_path = end2 + 1;
    int fd = open(file_path, O_RDONLY);
    if (fd < 0) return MPV_ERROR_LOADING_FAILED;

    tdvd_mpv_stream_t *s = (tdvd_mpv_stream_t *)calloc(1, sizeof(tdvd_mpv_stream_t));
    if (!s) {
        close(fd);
        return MPV_ERROR_NOMEM;
    }
    s->fd = fd;
    s->base_offset = base_offset;
    s->size = slice_size;
    s->pos = 0;

    info->cookie   = s;
    info->read_fn  = tdvd_stream_read;
    info->seek_fn  = tdvd_stream_seek;
    info->size_fn  = tdvd_stream_size;
    info->close_fn = tdvd_stream_close;
    return 0;
}

/*
 * mpv backend for player_adapter. All playback state (load/seek progress,
 * position, pause) lives in the shared adapter; this file only translates
 * adapter commands into mpv commands and mpv events into adapter notifications.
 * mpv's event queue is strictly ordered, so notifications pass seq 0.
 */
struct mpv_controller {
    mpv_handle *mpv;
    mpv_render_context *render_ctx;
    mpv_update_callback_t on_update;
    void *user_data;
    player_adapter_t adapter;
    atomic_bool needs_render;
    /* Audio track to (re)apply once the next file has loaded */
    atomic_int pending_aid;
    /* Subtitle track the VM chose (0 for none, PLAYER_SUB_LINE21 for closed
     * captions, or 1..N for external automatic subtitles). mpv resets track
     * selection on loadfile and eia_608 only appears once decoding starts, so
     * this is refreshed and re-applied on load and track-list changes */
    atomic_int pending_sid;
    atomic_int loaded_sub_count;
    atomic_int line21_sid;
    atomic_int external_sub_sids[16];
    /* Display aspect of the current video (width / height) x 10000, 0 if unknown */
    atomic_int display_aspect_e4;
    /* Current file duration in milliseconds, 0 if unknown */
    atomic_llong duration_ms;
    /* Current mute flag tracked via mpv property observation */
    atomic_bool muted;
};

static void send_aid_property_internal(mpv_handle *mpv, int aid) {
    if (aid <= 0) {
        const char *val = "no";
        mpv_set_property_async(mpv, 0, "aid", MPV_FORMAT_STRING, &val);
    } else {
        int64_t track_id = (int64_t)aid;
        mpv_set_property_async(mpv, 0, "aid", MPV_FORMAT_INT64, &track_id);
    }
}

static void send_pause_internal(mpv_handle *mpv, bool paused) {
    int p = paused ? 1 : 0;
    mpv_set_property_async(mpv, 0, "pause", MPV_FORMAT_FLAG, &p);
}

/* ---- player_adapter ops (called with the adapter lock held) ---- */

static int mpv_op_load_file(void *ctx, const char *video_path, const char *subfile_name,
                            const char *const *audio_paths, int audio_count,
                            const char *const *sub_paths, const char *const *sub_names, int sub_count,
                            uint64_t seq) {
    (void)subfile_name;
    (void)sub_names;
    (void)seq;
    mpv_controller_t *ctrl = (mpv_controller_t *)ctx;
    if (!ctrl || !ctrl->mpv || !video_path) return -1;

    /* Separate audio files (one per DVD audio stream) become audio tracks
     * 1..N of the next file. Set (or cleared) before every load: the option
     * applies to whichever file loads next, and requests run in order */
    if (audio_count < 0) audio_count = 0;
    if (audio_count > 32) audio_count = 32;
    mpv_node items[32];
    for (int i = 0; i < audio_count; i++) {
        items[i].format = MPV_FORMAT_STRING;
        items[i].u.string = (char *)audio_paths[i];
    }
    mpv_node_list list = { .num = audio_count, .values = items, .keys = NULL };
    mpv_node node = { .format = MPV_FORMAT_NODE_ARRAY, .u.list = &list };
    int err = mpv_set_property_async(ctrl->mpv, 0, "options/audio-files", MPV_FORMAT_NODE, &node);
    if (err < 0) {
        fprintf(stderr, "[mpv_controller] Couldn't set the audio files: %s\n", mpv_error_string(err));
    }

    if (sub_count < 0) sub_count = 0;
    if (sub_count > 16) sub_count = 16;
    mpv_node sub_items[16];
    for (int i = 0; i < sub_count; i++) {
        sub_items[i].format = MPV_FORMAT_STRING;
        sub_items[i].u.string = (char *)sub_paths[i];
    }
    mpv_node_list sub_list = { .num = sub_count, .values = sub_items, .keys = NULL };
    mpv_node sub_node = { .format = MPV_FORMAT_NODE_ARRAY, .u.list = &sub_list };
    err = mpv_set_property_async(ctrl->mpv, 0, "options/sub-files", MPV_FORMAT_NODE, &sub_node);
    if (err < 0) {
        fprintf(stderr, "[mpv_controller] Couldn't set the subtitle files: %s\n", mpv_error_string(err));
    }
    atomic_store(&ctrl->loaded_sub_count, sub_count);
    atomic_store(&ctrl->line21_sid, 0);
    for (int i = 0; i < 16; i++) {
        atomic_store(&ctrl->external_sub_sids[i], (i < sub_count) ? (i + 1) : 0);
    }

    atomic_store(&ctrl->duration_ms, 0);
    const char *args[] = {"loadfile", video_path, "replace", NULL};
    err = mpv_command_async(ctrl->mpv, 0, args);
    if (err < 0) {
        fprintf(stderr, "[mpv_controller] Failed to queue loadfile %s: %s\n", video_path, mpv_error_string(err));
        return err;
    }
    return 0;
}

static void mpv_op_seek_exact(void *ctx, uint64_t pts_nanos, bool paused, uint64_t seq) {
    (void)seq;
    mpv_controller_t *ctrl = (mpv_controller_t *)ctx;
    if (!ctrl || !ctrl->mpv) return;
    char pts_str[64];
    snprintf(pts_str, sizeof(pts_str), "%.6f", (double)pts_nanos / 1e9);
    const char *args[] = {"seek", pts_str, "absolute+exact", NULL};
    mpv_command_async(ctrl->mpv, 0, args);
    send_pause_internal(ctrl->mpv, paused);
}

static void mpv_op_set_paused(void *ctx, bool paused) {
    mpv_controller_t *ctrl = (mpv_controller_t *)ctx;
    if (!ctrl || !ctrl->mpv) return;
    send_pause_internal(ctrl->mpv, paused);
}

static void mpv_op_set_audio_track(void *ctx, int aid) {
    mpv_controller_t *ctrl = (mpv_controller_t *)ctx;
    if (!ctrl || !ctrl->mpv) return;
    atomic_store(&ctrl->pending_aid, aid);
    /* Setting aid before the file loads is overwritten by track auto-selection,
     * so it is also re-applied on MPV_EVENT_FILE_LOADED */
    send_aid_property_internal(ctrl->mpv, aid);
}

static void refresh_sub_track_ids(mpv_controller_t *ctrl) {
    if (!ctrl || !ctrl->mpv) return;
    int64_t count = 0;
    if (mpv_get_property(ctrl->mpv, "track-list/count", MPV_FORMAT_INT64, &count) < 0 || count <= 0) {
        return;
    }
    int line21 = 0;
    int ext_idx = 0;
    for (int64_t i = 0; i < count; i++) {
        char key[64];
        snprintf(key, sizeof(key), "track-list/%lld/type", (long long)i);
        char *type = mpv_get_property_string(ctrl->mpv, key);
        bool is_sub = (type && strcmp(type, "sub") == 0);
        mpv_free(type);
        if (!is_sub) continue;

        int64_t id = 0;
        snprintf(key, sizeof(key), "track-list/%lld/id", (long long)i);
        if (mpv_get_property(ctrl->mpv, key, MPV_FORMAT_INT64, &id) < 0 || id <= 0) continue;

        int ext = 0;
        snprintf(key, sizeof(key), "track-list/%lld/external", (long long)i);
        mpv_get_property(ctrl->mpv, key, MPV_FORMAT_FLAG, &ext);
        if (ext) {
            if (ext_idx < 16) {
                atomic_store(&ctrl->external_sub_sids[ext_idx++], (int)id);
            }
        } else if (line21 == 0) {
            line21 = (int)id;
        }
    }
    atomic_store(&ctrl->line21_sid, line21);
}

static void send_sid_property_internal(mpv_controller_t *ctrl, int sid) {
    if (!ctrl || !ctrl->mpv) return;
    int resolved = 0;
    if (sid == PLAYER_SUB_LINE21) {
        resolved = atomic_load(&ctrl->line21_sid);
    } else if (sid > 0) {
        resolved = (sid <= 16) ? atomic_load(&ctrl->external_sub_sids[sid - 1]) : sid;
        if (resolved <= 0) resolved = sid;
    }
    if (resolved <= 0) {
        const char *val = "no";
        mpv_set_property_async(ctrl->mpv, 0, "sid", MPV_FORMAT_STRING, &val);
    } else {
        int64_t track_id = (int64_t)resolved;
        mpv_set_property_async(ctrl->mpv, 0, "sid", MPV_FORMAT_INT64, &track_id);
    }
}

static void mpv_op_set_subtitle_track(void *ctx, int sid) {
    mpv_controller_t *ctrl = (mpv_controller_t *)ctx;
    if (!ctrl || !ctrl->mpv) return;
    atomic_store(&ctrl->pending_sid, sid);
    send_sid_property_internal(ctrl, sid);
}

static void mpv_op_osd_message(void *ctx, const char *msg) {
    mpv_controller_t *ctrl = (mpv_controller_t *)ctx;
    if (!ctrl || !ctrl->mpv || !msg) return;
    const char *args[] = {"show-text", msg, "2000", NULL};
    mpv_command_async(ctrl->mpv, 0, args);
}

static const player_adapter_ops_t s_mpv_player_ops = {
    .load_file = mpv_op_load_file,
    .seek_exact = mpv_op_seek_exact,
    .set_paused = mpv_op_set_paused,
    .set_audio_track = mpv_op_set_audio_track,
    .set_subtitle_track = mpv_op_set_subtitle_track,
    .osd_message = mpv_op_osd_message,
    .on_highlight = NULL,   /* SPU highlights are drawn by spu_compositor on the GL side */
    .on_state = NULL,
};

static void on_mpv_render_update_internal(void *ctx) {
    mpv_controller_t *ctrl = (mpv_controller_t *)ctx;
    if (ctrl) {
        atomic_store(&ctrl->needs_render, true);
        if (ctrl->on_update) {
            ctrl->on_update(ctrl->user_data);
        }
    }
}

mpv_controller_t *mpv_controller_init(void *(*get_proc_address)(void *, const char *),
                                     mpv_update_callback_t on_update,
                                     void *user_data) {
    mpv_controller_t *ctrl = (mpv_controller_t *)calloc(1, sizeof(mpv_controller_t));
    if (!ctrl) return NULL;

    ctrl->on_update = on_update;
    ctrl->user_data = user_data;
    player_adapter_init(&ctrl->adapter, &s_mpv_player_ops, ctrl);
    atomic_init(&ctrl->needs_render, false);
    atomic_init(&ctrl->pending_aid, 1);
    atomic_init(&ctrl->display_aspect_e4, 0);
    atomic_init(&ctrl->pending_sid, 0);
    atomic_init(&ctrl->loaded_sub_count, 0);
    atomic_init(&ctrl->line21_sid, 0);
    for (int i = 0; i < 16; i++) {
        atomic_init(&ctrl->external_sub_sids[i], 0);
    }
    atomic_init(&ctrl->duration_ms, 0);
    atomic_init(&ctrl->muted, false);

    ctrl->mpv = mpv_create();
    if (!ctrl->mpv) {
        fprintf(stderr, "[mpv_controller] Failed to create mpv handle\n");
        free(ctrl);
        return NULL;
    }

    /* Embed video inside our SDL/OpenGL render context if available, otherwise null VO */
    if (get_proc_address) {
        mpv_set_option_string(ctrl->mpv, "vo", "libmpv");
    } else {
        mpv_set_option_string(ctrl->mpv, "vo", "null");
    }
    mpv_set_option_string(ctrl->mpv, "hr-seek", "yes");
    /* The DVD VM chooses subtitles. mpv would otherwise show a video's line
     * 21 closed captions on its own, since it marks them as the default */
    mpv_set_option_string(ctrl->mpv, "sid", "no");
    mpv_set_option_string(ctrl->mpv, "keep-open", "yes");
    mpv_set_option_string(ctrl->mpv, "audio-pitch-correction", "no");
    mpv_set_option_string(ctrl->mpv, "terminal", "no");
    mpv_set_option_string(ctrl->mpv, "msg-level", "all=warn");

    int res = mpv_initialize(ctrl->mpv);
    if (res < 0) {
        fprintf(stderr, "[mpv_controller] Failed to initialize mpv: %s\n", mpv_error_string(res));
        mpv_destroy(ctrl->mpv);
        free(ctrl);
        return NULL;
    }

    /* Observe time-pos and pause asynchronously so background VM thread never blocks on mpv */
    mpv_observe_property(ctrl->mpv, 1, "time-pos", MPV_FORMAT_DOUBLE);
    mpv_observe_property(ctrl->mpv, 2, "pause", MPV_FORMAT_FLAG);
    mpv_observe_property(ctrl->mpv, 3, "video-params/aspect", MPV_FORMAT_DOUBLE);
    mpv_observe_property(ctrl->mpv, 4, "eof-reached", MPV_FORMAT_FLAG);
    mpv_observe_property(ctrl->mpv, 5, "duration", MPV_FORMAT_DOUBLE);
    mpv_observe_property(ctrl->mpv, 6, "mute", MPV_FORMAT_FLAG);
    mpv_observe_property(ctrl->mpv, 7, "track-list/count", MPV_FORMAT_INT64);

    /* Register the tdvd:// protocol, which reads a byte range of a .tdvd file in place */
    mpv_stream_cb_add_ro(ctrl->mpv, "tdvd", ctrl, tdvd_stream_open);

    if (get_proc_address) {
        mpv_opengl_init_params gl_init = {
            .get_proc_address = get_proc_address,
            .get_proc_address_ctx = NULL
        };
        mpv_render_param params[] = {
            {MPV_RENDER_PARAM_API_TYPE, MPV_RENDER_API_TYPE_OPENGL},
            {MPV_RENDER_PARAM_OPENGL_INIT_PARAMS, &gl_init},
            {0}
        };

        res = mpv_render_context_create(&ctrl->render_ctx, ctrl->mpv, params);
        if (res < 0) {
            fprintf(stderr, "[mpv_controller] Warning: mpv_render_context_create failed (%s)\n",
                    mpv_error_string(res));
            ctrl->render_ctx = NULL;
        } else {
            mpv_render_context_set_update_callback(ctrl->render_ctx, on_mpv_render_update_internal, ctrl);
        }
    }

    return ctrl;
}

void mpv_controller_destroy(mpv_controller_t *ctrl) {
    if (!ctrl) return;
    if (ctrl->render_ctx) {
        mpv_render_context_set_update_callback(ctrl->render_ctx, NULL, NULL);
        mpv_render_context_free(ctrl->render_ctx);
        ctrl->render_ctx = NULL;
    }
    if (ctrl->mpv) {
        mpv_terminate_destroy(ctrl->mpv);
        ctrl->mpv = NULL;
    }
    player_adapter_destroy(&ctrl->adapter);
    free(ctrl);
}

void mpv_controller_render(mpv_controller_t *ctrl, int width, int height) {
    if (!ctrl || !ctrl->render_ctx) return;

    mpv_opengl_fbo fbo = {
        .fbo = 0,
        .w = width,
        .h = height,
        .internal_format = 0,
    };
    int flip_y = 1;
    mpv_render_param params[] = {
        {MPV_RENDER_PARAM_OPENGL_FBO, &fbo},
        {MPV_RENDER_PARAM_FLIP_Y, &flip_y},
        {0}
    };
    mpv_render_context_render(ctrl->render_ctx, params);
    atomic_store(&ctrl->needs_render, false);
}

void mpv_controller_poll_events(mpv_controller_t *ctrl) {
    if (!ctrl || !ctrl->mpv) return;
    player_adapter_t *a = &ctrl->adapter;
    while (1) {
        mpv_event *event = mpv_wait_event(ctrl->mpv, 0);
        if (!event || event->event_id == MPV_EVENT_NONE) break;
        if (event->event_id == MPV_EVENT_FILE_LOADED) {
            int aid = atomic_load(&ctrl->pending_aid);
            if (aid > 0) {
                send_aid_property_internal(ctrl->mpv, aid);
            }
            send_sid_property_internal(ctrl, atomic_load(&ctrl->pending_sid));
            refresh_sub_track_ids(ctrl);
            send_sid_property_internal(ctrl, atomic_load(&ctrl->pending_sid));
            /* Dispatches any seek the VM requested while the file was loading */
            player_adapter_notify_file_loaded(a, 0);
        } else if (event->event_id == MPV_EVENT_PLAYBACK_RESTART) {
            /* Position arrives via the next time-pos change */
            player_adapter_notify_seek_completed(a, 0, -1);
        } else if (event->event_id == MPV_EVENT_PROPERTY_CHANGE) {
            mpv_event_property *prop = (mpv_event_property *)event->data;
            if (!prop || !prop->name) continue;
            if (strcmp(prop->name, "duration") == 0) {
                if (prop->format == MPV_FORMAT_DOUBLE && prop->data) {
                    double dur = *(double *)prop->data;
                    atomic_store(&ctrl->duration_ms,
                                 (dur > 0.0 && dur < 1e7) ? (long long)(dur * 1000.0 + 0.5) : 0);
                } else if (prop->format == MPV_FORMAT_NONE) {
                    atomic_store(&ctrl->duration_ms, 0);
                }
                continue;
            }
            if (!prop->data) continue;
            if (strcmp(prop->name, "time-pos") == 0 && prop->format == MPV_FORMAT_DOUBLE) {
                double sec = *(double *)prop->data;
                if (sec < 0.0) sec = 0.0;
                player_adapter_notify_time_pos(a, 0, (int64_t)(sec * 1e9));
            } else if (strcmp(prop->name, "pause") == 0 && prop->format == MPV_FORMAT_FLAG) {
                player_adapter_notify_paused(a, *(int *)prop->data != 0);
            } else if (strcmp(prop->name, "eof-reached") == 0 && prop->format == MPV_FORMAT_FLAG) {
                /* With keep-open=yes mpv pauses on the last frame; tell the VM the
                 * file is over so it does not wait for a clock that will never move */
                if (*(int *)prop->data) player_adapter_notify_ended(a, 0);
            } else if (strcmp(prop->name, "video-params/aspect") == 0 && prop->format == MPV_FORMAT_DOUBLE) {
                double aspect = *(double *)prop->data;
                if (aspect > 0.5 && aspect < 4.0) {
                    atomic_store(&ctrl->display_aspect_e4, (int)(aspect * 10000.0 + 0.5));
                }
            } else if (strcmp(prop->name, "mute") == 0 && prop->format == MPV_FORMAT_FLAG) {
                atomic_store(&ctrl->muted, *(int *)prop->data != 0);
            } else if (strcmp(prop->name, "track-list/count") == 0) {
                /* A closed caption or external subtitle track has appeared */
                refresh_sub_track_ids(ctrl);
                send_sid_property_internal(ctrl, atomic_load(&ctrl->pending_sid));
            }
        }
    }
}

bool mpv_controller_needs_render(mpv_controller_t *ctrl) {
    if (!ctrl) return false;
    if (ctrl->render_ctx) {
        uint64_t flags = mpv_render_context_update(ctrl->render_ctx);
        if (flags & MPV_RENDER_UPDATE_FRAME) {
            atomic_store(&ctrl->needs_render, true);
        }
    }
    return atomic_load(&ctrl->needs_render);
}

float mpv_controller_get_display_aspect(mpv_controller_t *ctrl) {
    int e4 = ctrl ? atomic_load(&ctrl->display_aspect_e4) : 0;
    return e4 > 0 ? (float)e4 / 10000.0f : 16.0f / 9.0f;
}

double mpv_controller_get_duration(mpv_controller_t *ctrl) {
    return ctrl ? (double)atomic_load(&ctrl->duration_ms) / 1000.0 : 0.0;
}

bool mpv_controller_is_muted(mpv_controller_t *ctrl) {
    return ctrl ? atomic_load(&ctrl->muted) : false;
}

void mpv_controller_set_muted(mpv_controller_t *ctrl, bool muted) {
    if (!ctrl || !ctrl->mpv) return;
    atomic_store(&ctrl->muted, muted);
    int m = muted ? 1 : 0;
    mpv_set_property_async(ctrl->mpv, 0, "mute", MPV_FORMAT_FLAG, &m);
    mpv_op_osd_message(ctrl, muted ? "Muted" : "Unmuted");
}

mpv_handle *mpv_controller_get_handle(mpv_controller_t *ctrl) {
    return ctrl ? ctrl->mpv : NULL;
}

player_adapter_t *mpv_controller_get_adapter(mpv_controller_t *ctrl) {
    return ctrl ? &ctrl->adapter : NULL;
}
