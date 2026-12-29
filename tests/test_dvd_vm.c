/*
 * DVD VM tests, run against tests/fixtures/TestDisc.tdvd, a small synthetic
 * disc (see tests/fixtures/make-test-disc.sh for what's on it).
 *
 * The VM runs without a player here, so the test follows it through the
 * events it reports: which video it loads (the menu's or the title's),
 * seeks, the active menu button, and on-screen messages.
 */

#include <assert.h>
#include <dirent.h>
#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>
#include "dvd_vm_bridge.h"
#include "mvob_parser.h"
#include "player_adapter.h"
#include "spu_compositor.h"

#define MENU_VIDEO "VTS_01_0_VIDEO.mp4"
#define TITLE_VIDEO "VTS_01_VIDEO.mp4"
#define SEC 1000000000LL
#define MAX_SEEK_LOG 256

typedef struct {
    pthread_mutex_t lock;
    char video[64];
    int loads;
    int64_t seek_pts;
    int seeks;
    int64_t seek_log[MAX_SEEK_LOG];
    int active_button;
    int button_count;
    char osd[256];
    int osds;
    int domain;
    int pgc_nr;
    int cell_nr;
    int paused;
    int pause_events;
} observed_t;

static observed_t obs = { .lock = PTHREAD_MUTEX_INITIALIZER, .seek_pts = -1 };

static void on_event(void *user_data, const dvd_vm_event_t *ev) {
    (void)user_data;
    pthread_mutex_lock(&obs.lock);
    switch (ev->type) {
    case DVD_VM_EVENT_LOAD_VIDEO:
        snprintf(obs.video, sizeof(obs.video), "%s", ev->video_name ? ev->video_name : "");
        obs.loads++;
        break;
    case DVD_VM_EVENT_SEEK:
        obs.seek_pts = ev->pts_nanos;
        if (obs.seeks < MAX_SEEK_LOG)
            obs.seek_log[obs.seeks] = ev->pts_nanos;
        obs.seeks++;
        break;
    case DVD_VM_EVENT_HIGHLIGHT:
        obs.active_button = ev->active_button;
        obs.button_count = ev->button_count;
        break;
    case DVD_VM_EVENT_OSD:
        snprintf(obs.osd, sizeof(obs.osd), "%s", ev->osd_message ? ev->osd_message : "");
        obs.osds++;
        break;
    case DVD_VM_EVENT_STATE:
        obs.domain = ev->domain;
        obs.pgc_nr = ev->pgc_nr;
        obs.cell_nr = ev->cell_nr;
        break;
    case DVD_VM_EVENT_PAUSE:
        obs.paused = ev->paused ? 1 : 0;
        obs.pause_events++;
        break;
    default:
        break;
    }
    pthread_mutex_unlock(&obs.lock);
}

static observed_t snapshot(void) {
    pthread_mutex_lock(&obs.lock);
    observed_t s = obs;
    pthread_mutex_unlock(&obs.lock);
    return s;
}

static double now_sec(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (double)ts.tv_sec + ts.tv_nsec / 1e9;
}

/* Poll until cond(snapshot) holds, up to 3 seconds */
static int wait_until(int (*cond)(const observed_t *, const void *), const void *arg) {
    double deadline = now_sec() + 3.0;
    while (now_sec() < deadline) {
        observed_t s = snapshot();
        if (cond(&s, arg)) return 1;
        usleep(10000);
    }
    return 0;
}

static int playing(const observed_t *s, const void *name) {
    return strcmp(s->video, (const char *)name) == 0;
}
static int button_is(const observed_t *s, const void *n) {
    return s->active_button == *(const int *)n;
}
static int seeked_since(const observed_t *s, const void *n) {
    return s->seeks > *(const int *)n;
}
static int osd_since(const observed_t *s, const void *n) {
    return s->osds > *(const int *)n;
}
static int loaded_since(const observed_t *s, const void *n) {
    return s->loads > *(const int *)n;
}
static int in_vtstt_pgc(const observed_t *s, const void *n) {
    return s->domain == 3 && s->pgc_nr == *(const int *)n;
}
static int button_count_is(const observed_t *s, const void *n) {
    return s->button_count == *(const int *)n;
}
static int pause_events_since(const observed_t *s, const void *n) {
    return s->pause_events > *(const int *)n;
}

#define EXPECT(cond, ...) do { \
    if (!(cond)) { \
        fprintf(stderr, "FAILED: " __VA_ARGS__); \
        fprintf(stderr, "\n  (%s:%d)\n", __FILE__, __LINE__); \
        exit(1); \
    } \
} while (0)

static void expect_playing(const char *name, const char *step) {
    EXPECT(wait_until(playing, name), "%s: expected %s to be loaded, have \"%s\"",
           step, name, snapshot().video);
}

typedef struct {
    int seeks_before;
    double sec;
} seek_expect_t;

static int seeked_near(const observed_t *s, const void *arg) {
    const seek_expect_t *w = (const seek_expect_t *)arg;
    int end = s->seeks < MAX_SEEK_LOG ? s->seeks : MAX_SEEK_LOG;
    for (int i = w->seeks_before; i < end; i++) {
        double got = s->seek_log[i] >= 0 ? (double)s->seek_log[i] / SEC : -1.0;
        if (got >= w->sec - 1.0 && got <= w->sec + 1.0)
            return 1;
    }
    return 0;
}

/* Wait for a SEEK event near `sec` seconds since `seeks_before`. Scanning the
 * recorded seek log avoids racing a short follow-up VOBU (e.g. a 75 ms tail
 * finishing and jumping back to 0.00 s in the menu). */
static void expect_position(double sec, int seeks_before, const char *step) {
    seek_expect_t want = { .seeks_before = seeks_before, .sec = sec };
    if (!wait_until(seeked_near, &want)) {
        observed_t s = snapshot();
        int64_t pts = (s.seeks > seeks_before) ? s.seek_pts : -1;
        double got = pts >= 0 ? (double)pts / SEC : -1.0;
        EXPECT(0, "%s: expected position near %.1fs, got %.2fs (seeks %d -> %d)",
               step, sec, got, seeks_before, s.seeks);
    }
}

static void put_be16(uint8_t *p, uint16_t v) {
    p[0] = (uint8_t)(v >> 8);
    p[1] = (uint8_t)(v & 0xFF);
}

static void put_be32(uint8_t *p, uint32_t v) {
    p[0] = (uint8_t)(v >> 24);
    p[1] = (uint8_t)((v >> 16) & 0xFF);
    p[2] = (uint8_t)((v >> 8) & 0xFF);
    p[3] = (uint8_t)(v & 0xFF);
}

static void write_pgc_block(uint8_t *buf, size_t base, uint8_t nr_cells, uint32_t uops,
                            const uint8_t *pre, uint16_t n_pre,
                            const uint8_t *post, uint16_t n_post,
                            const uint8_t *ccmd, uint16_t n_cell,
                            const uint32_t *first_sec, const uint32_t *last_sec,
                            const uint8_t *still, const uint8_t *ccmd_nr,
                            const uint16_t *vob_id, const uint8_t *c_id) {
    buf[base + 2] = 1;
    buf[base + 3] = nr_cells;
    put_be32(buf + base + 8, uops);
    put_be32(buf + base + 0x1C, 0x80000000U); /* subp_control[0] */
    put_be32(buf + base + 0xA4 + 4, 0x00EA8080U); /* palette[1] white */
    put_be32(buf + base + 0xA4 + 8, 0x0051F05AU); /* palette[2] red */

    size_t off = 236;
    if (n_pre + n_post + n_cell > 0) {
        put_be16(buf + base + 0xE4, (uint16_t)off);
        put_be16(buf + base + off + 0, n_pre);
        put_be16(buf + base + off + 2, n_post);
        put_be16(buf + base + off + 4, n_cell);
        off += 8;
        if (n_pre)  { memcpy(buf + base + off, pre, n_pre * 8); off += n_pre * 8; }
        if (n_post) { memcpy(buf + base + off, post, n_post * 8); off += n_post * 8; }
        if (n_cell) { memcpy(buf + base + off, ccmd, n_cell * 8); off += n_cell * 8; }
    }
    put_be16(buf + base + 0xE6, (uint16_t)off);
    buf[base + off] = 1;
    off += 4;
    put_be16(buf + base + 0xE8, (uint16_t)off);
    for (uint8_t c = 0; c < nr_cells; c++) {
        uint8_t *cp = buf + base + off + c * 24;
        cp[2] = still[c];
        cp[3] = ccmd_nr[c];
        put_be32(cp + 8, first_sec[c]);
        put_be32(cp + 20, last_sec[c]);
    }
    off += nr_cells * 24;
    put_be16(buf + base + 0xEA, (uint16_t)off);
    for (uint8_t c = 0; c < nr_cells; c++) {
        uint8_t *pos = buf + base + off + c * 4;
        put_be16(pos, vob_id[c]);
        pos[3] = c_id[c];
    }
}

static void encode_btni(uint8_t *e, uint8_t coln, uint16_t x1, uint16_t x2,
                        uint8_t aa, uint16_t y1, uint16_t y2,
                        uint8_t up, uint8_t down, uint8_t left, uint8_t right,
                        const uint8_t cmd[8]) {
    e[0] = (uint8_t)(((coln & 3) << 6) | ((x1 >> 4) & 0x3F));
    e[1] = (uint8_t)(((x1 & 0x0F) << 4) | ((x2 >> 8) & 0x03));
    e[2] = (uint8_t)(x2 & 0xFF);
    e[3] = (uint8_t)(((aa & 3) << 6) | ((y1 >> 4) & 0x3F));
    e[4] = (uint8_t)(((y1 & 0x0F) << 4) | ((y2 >> 8) & 0x03));
    e[5] = (uint8_t)(y2 & 0xFF);
    e[6] = up & 0x3F;
    e[7] = down & 0x3F;
    e[8] = left & 0x3F;
    e[9] = right & 0x3F;
    memcpy(e + 10, cmd, 8);
}

static void write_nv_pck(FILE *f, uint32_t lbn, uint16_t vob_id, uint8_t c_id,
                         uint8_t hli_ss, uint8_t btn_ns, uint8_t fosl, bool include_btns) {
    uint8_t sec[DVD_SECTOR_SIZE];
    memset(sec, 0, sizeof(sec));
    sec[0] = 0x00; sec[1] = 0x00; sec[2] = 0x01; sec[3] = 0xBA; sec[13] = 0xF8;
    sec[38] = 0x00; sec[39] = 0x00; sec[40] = 0x01; sec[41] = 0xBF; sec[44] = 0x00;
    uint8_t *pci = sec + 45;
    put_be32(pci, lbn);
    put_be32(pci + 8, 0x00000000U);
    put_be16(pci + 0x60, hli_ss);
    if (include_btns) {
        pci[0x71] = btn_ns;
        pci[0x72] = 0; /* nsl_btn_ns intentionally 0 to verify real-disc btn_ns offset */
        pci[0x74] = fosl;
        /* Col 1: sel col=[2,1,1,0] contr=[15,0,0,0] (0x2110F000), act col=0x1110F000 */
        put_be32(pci + 0x76, 0x2110F000U);
        put_be32(pci + 0x7A, 0x1110F000U);
        /* B1 (outer): aa=0, U=0 (unset!), D=2 (win aa=1), L=3 (trap aa=1), R=4, cmd=Nop */
        static const uint8_t cmd_nop[8] = {0};
        static const uint8_t cmd_win[8] = {0x71, 0x00, 0x00, 0x00, 0x00, 0x02, 0x00, 0x00}; /* Mov GPRM[0], 2 */
        static const uint8_t cmd_trap[8] = {0x20, 0x04, 0x00, 0x00, 0x00, 0x00, 0x00, 0x02}; /* LinkPGCN 2 */
        encode_btni(pci + 0x8E + 0 * 18, 1, 100, 300, 0, 100, 300, 0, 2, 3, 4, cmd_nop);
        encode_btni(pci + 0x8E + 1 * 18, 1, 110, 130, 1, 250, 280, 1, 2, 2, 2, cmd_win);
        encode_btni(pci + 0x8E + 2 * 18, 1, 170, 190, 1, 250, 280, 3, 3, 3, 1, cmd_trap);
        encode_btni(pci + 0x8E + 3 * 18, 1, 140, 160, 0, 140, 160, 4, 4, 4, 4, cmd_nop);
    }
    sec[1024] = 0x00; sec[1025] = 0x00; sec[1026] = 0x01; sec[1027] = 0xBF; sec[1030] = 0x01;
    put_be16(sec + 1055, vob_id);
    sec[1058] = c_id;
    assert(fwrite(sec, 1, sizeof(sec), f) == sizeof(sec));
}

static void write_spu_fsta_sector(FILE *f) {
    uint8_t sec[DVD_SECTOR_SIZE];
    memset(sec, 0, sizeof(sec));
    sec[0] = 0x00; sec[1] = 0x00; sec[2] = 0x01; sec[3] = 0xBA; sec[13] = 0xF8;
    sec[14] = 0x00; sec[15] = 0x00; sec[16] = 0x01; sec[17] = 0xBD;
    sec[20] = 0x80; sec[21] = 0x80; sec[22] = 0x05;
    sec[28] = 0x20; /* substream 0x20 */
    uint8_t *p = sec + 29;
    /* SPU filling (100,100)-(130,103) with pixel value 3 (high nibble of SET_COLOR/CONTR) */
    p[4] = 0x23; p[5] = 0x23; /* 8px color 3 top rows */
    p[6] = 0x23; p[7] = 0x23; /* bottom rows */
    uint16_t dcsq = 8;
    p[8] = 0; p[9] = 0; p[10] = 0; p[11] = (uint8_t)dcsq;
    p[12] = 0x00; /* FSTA_DSP */
    p[13] = 0x03; p[14] = 0x32; p[15] = 0x10; /* SET_COLOR */
    p[16] = 0x04; p[17] = 0x00; p[18] = 0x00; /* SET_CONTR: hidden unless highlighted */
    /* SET_DAREA col 100..107 (0x064..0x06B), row 100..103 (0x064..0x067) */
    p[19] = 0x05;
    p[20] = 0x06; p[21] = 0x40; p[22] = 0x6B;
    p[23] = 0x06; p[24] = 0x40; p[25] = 0x67;
    p[26] = 0x06; p[27] = 0x00; p[28] = 0x04; p[29] = 0x00; p[30] = 0x06;
    p[31] = 0xFF;
    uint16_t total = 32;
    put_be16(p, total);
    put_be16(p + 2, dcsq);
    put_be16(sec + 18, (uint16_t)(6 + 5 + 1 + total));
    assert(fwrite(sec, 1, sizeof(sec), f) == sizeof(sec));
}

static void write_vref_sector(FILE *f, uint32_t vidx, uint64_t pts_ns, uint32_t dur_ns) {
    mvob_video_ref_t ref;
    memset(&ref, 0, sizeof(ref));
    ref.magic = MVOB_MAGIC_BE;
    ref.version = MVOB_VERSION;
    ref.vts_id = 1;
    ref.vobu_index = vidx;
    ref.pts_nanos = pts_ns;
    ref.duration_nanos = dur_ns;
    ref.is_idr = 1;
    uint8_t sec[DVD_SECTOR_SIZE];
    mvob_create_dummy_video_sector(sec, sizeof(sec), &ref);
    assert(fwrite(sec, 1, sizeof(sec), f) == sizeof(sec));
}

static void cleanup_temp_dir(const char *dir) {
    DIR *d = opendir(dir);
    if (!d) return;
    struct dirent *de;
    char path[1024];
    while ((de = readdir(d)) != NULL) {
        if (strcmp(de->d_name, ".") == 0 || strcmp(de->d_name, "..") == 0) continue;
        snprintf(path, sizeof(path), "%s/%s", dir, de->d_name);
        unlink(path);
    }
    closedir(d);
    rmdir(dir);
}

static int visible_in(spu_compositor_t *spu, int x0, int y0, int x1, int y1);

static void test_bov_synthetic(void) {
    printf("=== Running Synthetic BOV / Forced SPU / UOP Tests ===\n");
    char dir[] = "/tmp/tinydvd_bov_test_XXXXXX";
    assert(mkdtemp(dir) != NULL);

    /* 1. VIDEO_TS.IFO */
    uint8_t vmg[6144];
    memset(vmg, 0, sizeof(vmg));
    memcpy(vmg, "DVDVIDEO-VMG", 12);
    put_be32(vmg + 0x84, 0x400);
    put_be32(vmg + 0xC4, 1);
    put_be32(vmg + 0xC8, 2);
    static const uint8_t fp_pre[8] = {0x30, 0x02, 0x00, 0x00, 0x00, 0x01, 0x00, 0x00}; /* JumpTT 1 */
    uint32_t dummy0 = 0; uint8_t zero = 0; uint16_t v1 = 1;
    write_pgc_block(vmg, 0x400, 0, 0, fp_pre, 1, NULL, 0, NULL, 0, &dummy0, &dummy0, &zero, &zero, &v1, &zero);
    put_be16(vmg + 2048, 1);
    put_be16(vmg + 2048 + 8 + 2, 1);
    vmg[2048 + 8 + 6] = 1; vmg[2048 + 8 + 7] = 1;
    put_be16(vmg + 4096, 1);
    put_be32(vmg + 4096 + 8 + 4, 16);
    put_be16(vmg + 4112, 1);
    vmg[4112 + 8] = 0x82;
    put_be32(vmg + 4112 + 8 + 4, 16);
    write_pgc_block(vmg, 4128, 0, 0, NULL, 0, NULL, 0, NULL, 0, &dummy0, &dummy0, &zero, &zero, &v1, &zero);

    char p[1024];
    snprintf(p, sizeof(p), "%s/VIDEO_TS.IFO", dir);
    FILE *f = fopen(p, "wb"); assert(f && fwrite(vmg, 1, sizeof(vmg), f) == sizeof(vmg)); fclose(f);

    /* 2. VTS_01_0.IFO */
    uint8_t vts[8192];
    memset(vts, 0, sizeof(vts));
    memcpy(vts, "DVDVIDEO-VTS", 12);
    put_be32(vts + 0xC8, 1);
    put_be32(vts + 0xCC, 2);
    put_be32(vts + 0xD0, 3);
    /* 32 subtitle streams declared but only stream 0 available in the PGC, as
     * some discs do: only stream 0 may be offered */
    put_be16(vts + 0x254, 32);
    vts[0x201] = 0x80; /* the titles' video carries line 21 captions (field 1) */
    put_be16(vts + 0x256 + 2, 0x656E);
    put_be16(vts + 2048, 1);
    put_be32(vts + 2048 + 4, 15);
    put_be32(vts + 2048 + 8, 12);
    put_be16(vts + 2048 + 12, 1);
    put_be16(vts + 2048 + 14, 1);

    put_be16(vts + 4096, 3);
    vts[4096 + 8] = 0x81; put_be32(vts + 4096 + 8 + 4, 32);
    vts[4096 + 16] = 0x01; put_be32(vts + 4096 + 16 + 4, 512);
    vts[4096 + 24] = 0x01; put_be32(vts + 4096 + 24 + 4, 1024);

    static const uint8_t p1_pre[8]  = {0x71, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00}; /* Mov GPRM[0], 0 */
    static const uint8_t p1_post[8] = {0x20, 0x04, 0x00, 0x00, 0x00, 0x00, 0x00, 0x03}; /* LinkPGCN 3 (win) */
    static const uint8_t p1_cell[8] = {0x20, 0xB4, 0x00, 0x00, 0x00, 0x02, 0x00, 0x02}; /* if (GPRM[0]!=2) LinkPGCN 2 */
    uint32_t fsec1 = 0, lsec1 = 8; uint8_t st0 = 0, cc1 = 1, c1 = 1; uint16_t v_id1 = 1;
    write_pgc_block(vts, 4096 + 32, 1, 0x01E0FBE7U, p1_pre, 1, p1_post, 1, p1_cell, 1, &fsec1, &lsec1, &st0, &cc1, &v_id1, &c1);
    uint32_t fsec2 = 9, lsec2 = 10; uint8_t st255 = 255, cc0 = 0; uint16_t v_id2 = 2;
    write_pgc_block(vts, 4096 + 512, 1, 0, NULL, 0, NULL, 0, NULL, 0, &fsec2, &lsec2, &st255, &cc0, &v_id2, &c1);
    uint32_t fsec3 = 11, lsec3 = 12; uint16_t v_id3 = 3;
    write_pgc_block(vts, 4096 + 1024, 1, 0, NULL, 0, NULL, 0, NULL, 0, &fsec3, &lsec3, &st255, &cc0, &v_id3, &c1);

    put_be16(vts + 6144, 1); put_be32(vts + 6144 + 8 + 4, 16);
    put_be16(vts + 6160, 1); vts[6160 + 8] = 0x83; put_be32(vts + 6160 + 8 + 4, 16);
    write_pgc_block(vts, 6176, 0, 0, NULL, 0, NULL, 0, NULL, 0, &dummy0, &dummy0, &zero, &zero, &v1, &zero);

    snprintf(p, sizeof(p), "%s/VTS_01_0.IFO", dir);
    f = fopen(p, "wb"); assert(f && fwrite(vts, 1, sizeof(vts), f) == sizeof(vts)); fclose(f);

    /* 3. VTS_01_1.mvob */
    snprintf(p, sizeof(p), "%s/VTS_01_1.mvob", dir);
    f = fopen(p, "wb"); assert(f != NULL);
    /* VOBU 0 (lbn 0..1): pre-decision (0.4s) */
    write_nv_pck(f, 0, 1, 1, 0, 0, 0, false);
    write_vref_sector(f, 0, 0ULL, 400000000U);
    /* VOBU 1 (lbn 2..4): hli_ss=1 + FSTA_DSP SPU (1.2s) */
    write_nv_pck(f, 2, 1, 1, 1, 4, 1, true);
    write_vref_sector(f, 1, 400000000ULL, 1200000000U);
    write_spu_fsta_sector(f);
    /* VOBU 2 (lbn 5..6): hli_ss=3 reset fosl=1 (1.2s) */
    write_nv_pck(f, 5, 1, 1, 3, 4, 1, true);
    write_vref_sector(f, 2, 1600000000ULL, 1200000000U);
    /* VOBU 3 (lbn 7..8): hli_ss=2 keep state (0.2s) */
    write_nv_pck(f, 7, 1, 1, 2, 4, 1, true);
    write_vref_sector(f, 3, 2800000000ULL, 200000000U);
    /* VOBU 4 (lbn 9..10): Death PGC 2 */
    write_nv_pck(f, 9, 2, 1, 0, 0, 0, false);
    write_vref_sector(f, 4, 3000000000ULL, 200000000U);
    /* VOBU 5 (lbn 11..12): Win PGC 3 */
    write_nv_pck(f, 11, 3, 1, 0, 0, 0, false);
    write_vref_sector(f, 5, 3200000000ULL, 200000000U);
    fclose(f);

    memset(&obs, 0, sizeof(obs));
    pthread_mutex_init(&obs.lock, NULL);
    obs.seek_pts = -1;
    spu_compositor_t *spu = spu_compositor_create();
    assert(spu != NULL);
    dvd_vm_bridge_t *vm = dvd_vm_bridge_init(dir, NULL, spu);
    assert(vm != NULL);
    dvd_vm_bridge_set_event_callback(vm, on_event, NULL);
    assert(dvd_vm_bridge_start(vm));

    int pgc1 = 1, pgc3 = 3, four = 4, one = 1, b4 = 4, zero_seeks = 0;
    EXPECT(wait_until(in_vtstt_pgc, &pgc1), "synthetic BOV: never entered VTSTT PGC 1");
    EXPECT(wait_until(seeked_since, &zero_seeks), "synthetic BOV: VOBU 0 never started");
    int seeks_before = snapshot().seeks;
    dvd_vm_bridge_right_button(vm);
    usleep(30000);
    dvd_vm_bridge_left_button(vm);
    usleep(30000);
    EXPECT(snapshot().seeks == seeks_before, "synthetic BOV: early arrow keys caused seek! (%d -> %d, pts=%lld, pgc=%d, btn=%d/%d)",
           seeks_before, snapshot().seeks, (long long)snapshot().seek_pts, snapshot().pgc_nr, snapshot().active_button, snapshot().button_count);

    EXPECT(wait_until(button_count_is, &four), "synthetic BOV: HLI buttons did not activate in VTSTT");
    EXPECT(snapshot().active_button == 1, "synthetic BOV: expected fosl=1 active");
    usleep(30000);
    EXPECT(visible_in(spu, 100, 100, 108, 104) > 0, "synthetic BOV: FSTA_DSP SPU did not render in VTSTT");

    /* Hover over trap button B3 (aa=1): must highlight B3 without triggering LinkPGCN 2 death! */
    dvd_vm_bridge_mouse_move(vm, 180, 265);
    int three = 3;
    EXPECT(wait_until(button_is, &three), "synthetic BOV: hover didn't update highlight");
    usleep(30000);
    EXPECT(snapshot().pgc_nr == 1, "synthetic BOV: hover triggered auto_action_mode!");

    /* Click inside overlapping inner B4 (140..160) inside B1 (100..300): picks smallest area B4 */
    dvd_vm_bridge_mouse_click(vm, 150, 150);
    EXPECT(wait_until(button_is, &b4), "synthetic BOV: overlap click picked outer B1 instead of inner B4");

    /* Wait for VOBU 2 (hli_ss=3) to reset fosl=1 */
    EXPECT(wait_until(button_is, &one), "synthetic BOV: hli_ss=3 did not reset active button to fosl=1");

    /* Pause (Space / toggle_pause) in VTSTT during active BOV must toggle pause without activating B1 */
    int pev = snapshot().pause_events;
    dvd_vm_bridge_toggle_pause(vm);
    EXPECT(wait_until(pause_events_since, &pev), "synthetic BOV: toggle_pause did not emit pause event");
    EXPECT(snapshot().paused == 1 && snapshot().pgc_nr == 1,
           "synthetic BOV: toggle_pause activated button instead of pausing (paused=%d pgc=%d)",
           snapshot().paused, snapshot().pgc_nr);
    pev = snapshot().pause_events;
    dvd_vm_bridge_toggle_pause_only(vm);
    EXPECT(wait_until(pause_events_since, &pev), "synthetic BOV: toggle_pause_only did not resume");
    EXPECT(snapshot().paused == 0 && snapshot().pgc_nr == 1,
           "synthetic BOV: toggle_pause_only state unexpected (paused=%d pgc=%d)",
           snapshot().paused, snapshot().pgc_nr);

    /* Subtitle cycling offers only the PGC's available stream, not all 32
     * declared, then the line 21 captions the IFO says the video has:
     * Off -> Track 1 -> Closed Captions -> Off */
    static const char *const cycle[] = { "Track 1", "Closed Captions (line 21)", "Off" };
    for (int i = 0; i < 3; i++) {
        int osds = snapshot().osds;
        dvd_vm_bridge_cycle_subtitles(vm);
        EXPECT(wait_until(osd_since, &osds), "synthetic BOV: cycle subtitles showed no message");
        EXPECT(strstr(snapshot().osd, cycle[i]) != NULL,
               "synthetic BOV: subtitle press %d showed \"%s\", expected %s", i + 1, snapshot().osd, cycle[i]);
    }

    /* Press UP on B1 (where U=0 unset and L=3 trap): must NOT cross-wire to Left trap! */
    dvd_vm_bridge_up_button(vm);
    usleep(50000);
    EXPECT(snapshot().pgc_nr == 1 && snapshot().active_button == 1,
           "synthetic BOV: unset Up cross-wired to Left trap! pgc=%d btn=%d",
           snapshot().pgc_nr, snapshot().active_button);

    /* Press DOWN (B1->B2 aa=1 Mov GPRM[0]=2) and reach Win PGC 3 */
    dvd_vm_bridge_down_button(vm);
    EXPECT(wait_until(in_vtstt_pgc, &pgc3),
           "synthetic BOV: winning BOV move did not reach Win PGC 3 (pgc=%d)", snapshot().pgc_nr);

    dvd_vm_bridge_stop(vm);
    dvd_vm_bridge_destroy(vm);
    spu_compositor_destroy(spu);
    cleanup_temp_dir(dir);
    printf("Synthetic BOV / Forced SPU / UOP tests: OK\n");
}

static void run_missing_vts_case(const char *label, bool include_menu, const char *expected_video) {
    char dir[] = "/tmp/tinydvd_miss_test_XXXXXX";
    assert(mkdtemp(dir) != NULL);

    /* VIDEO_TS.IFO: 2 titles (TT 1 -> VTS 1, TT 2 -> VTS 2 which is missing).
     * First Play jumps directly to TT 2 (missing VTS 2). */
    uint8_t vmg[6144];
    memset(vmg, 0, sizeof(vmg));
    memcpy(vmg, "DVDVIDEO-VMG", 12);
    put_be32(vmg + 0x84, 0x400);
    put_be32(vmg + 0xC4, 1);
    put_be32(vmg + 0xC8, 2);
    static const uint8_t fp_pre[8] = {0x30, 0x02, 0x00, 0x00, 0x00, 0x02, 0x00, 0x00}; /* JumpTT 2 */
    uint32_t dummy0 = 0; uint8_t zero = 0; uint16_t v1 = 1;
    write_pgc_block(vmg, 0x400, 0, 0, fp_pre, 1, NULL, 0, NULL, 0, &dummy0, &dummy0, &zero, &zero, &v1, &zero);
    put_be16(vmg + 2048, 2);
    put_be16(vmg + 2048 + 8 + 2, 1);
    vmg[2048 + 8 + 6] = 1; vmg[2048 + 8 + 7] = 1;
    put_be16(vmg + 2048 + 8 + 12 + 2, 1);
    vmg[2048 + 8 + 12 + 6] = 2; vmg[2048 + 8 + 12 + 7] = 1;
    put_be16(vmg + 4096, 1);
    put_be32(vmg + 4096 + 8 + 4, 16);
    put_be16(vmg + 4112, 1);
    vmg[4112 + 8] = 0x82;
    put_be32(vmg + 4112 + 8 + 4, 16);
    write_pgc_block(vmg, 4128, 0, 0, NULL, 0, NULL, 0, NULL, 0, &dummy0, &dummy0, &zero, &zero, &v1, &zero);

    char p[1024];
    snprintf(p, sizeof(p), "%s/VIDEO_TS.IFO", dir);
    FILE *f = fopen(p, "wb"); assert(f && fwrite(vmg, 1, sizeof(vmg), f) == sizeof(vmg)); fclose(f);

    /* VTS_01_0.IFO: 1 menu PGC (root menu, 1 cell, still=0xFF) + 1 title PGC (1 cell) */
    uint8_t vts[8192];
    memset(vts, 0, sizeof(vts));
    memcpy(vts, "DVDVIDEO-VTS", 12);
    put_be32(vts + 0xC8, 1);
    put_be32(vts + 0xCC, 2);
    put_be32(vts + 0xD0, 3);
    put_be16(vts + 2048, 1);
    put_be32(vts + 2048 + 4, 15);
    put_be32(vts + 2048 + 8, 12);
    put_be16(vts + 2048 + 12, 1);
    put_be16(vts + 2048 + 14, 1);

    put_be16(vts + 4096, 1);
    vts[4096 + 8] = 0x81; put_be32(vts + 4096 + 8 + 4, 16);
    uint32_t fsec = 0, lsec = 1; uint8_t st0 = 0, st255 = 255, cc0 = 0, c1 = 1; uint16_t vid1 = 1;
    write_pgc_block(vts, 4096 + 16, 1, 0, NULL, 0, NULL, 0, NULL, 0, &fsec, &lsec, &st0, &cc0, &vid1, &c1);

    put_be16(vts + 6144, 1); put_be32(vts + 6144 + 8 + 4, 16);
    put_be16(vts + 6160, 1); vts[6160 + 8] = 0x83; put_be32(vts + 6160 + 8 + 4, 16);
    write_pgc_block(vts, 6176, 1, 0, NULL, 0, NULL, 0, NULL, 0, &fsec, &lsec, &st255, &cc0, &vid1, &c1);

    snprintf(p, sizeof(p), "%s/VTS_01_0.IFO", dir);
    f = fopen(p, "wb"); assert(f && fwrite(vts, 1, sizeof(vts), f) == sizeof(vts)); fclose(f);

    /* Companion MVOBs and dummy MP4s */
    if (include_menu) {
        snprintf(p, sizeof(p), "%s/VTS_01_0.mvob", dir);
        f = fopen(p, "wb"); assert(f != NULL);
        write_nv_pck(f, 0, 1, 1, 0, 0, 0, false);
        write_vref_sector(f, 0, 0ULL, 500000000U);
        fclose(f);
        snprintf(p, sizeof(p), "%s/VTS_01_0_VIDEO.mp4", dir);
        f = fopen(p, "wb"); assert(f && fwrite("MP4", 1, 3, f) == 3); fclose(f);
    }
    snprintf(p, sizeof(p), "%s/VTS_01_1.mvob", dir);
    f = fopen(p, "wb"); assert(f != NULL);
    write_nv_pck(f, 0, 1, 1, 0, 0, 0, false);
    write_vref_sector(f, 0, 0ULL, 500000000U);
    fclose(f);
    snprintf(p, sizeof(p), "%s/VTS_01_VIDEO.mp4", dir);
    f = fopen(p, "wb"); assert(f && fwrite("MP4", 1, 3, f) == 3); fclose(f);

    memset(&obs, 0, sizeof(obs));
    pthread_mutex_init(&obs.lock, NULL);
    obs.seek_pts = -1;
    spu_compositor_t *spu = spu_compositor_create();
    assert(spu != NULL);
    dvd_vm_bridge_t *vm = dvd_vm_bridge_init(dir, NULL, spu);
    assert(vm != NULL);
    dvd_vm_bridge_set_event_callback(vm, on_event, NULL);
    assert(dvd_vm_bridge_start(vm));

    EXPECT(wait_until(playing, expected_video), "%s: expected fallback to %s, got %s",
           label, expected_video, snapshot().video);
    EXPECT(strstr(snapshot().osd, "Skipped missing title set 2") != NULL,
           "%s: expected OSD mentioning missing title set 2, got \"%s\"", label, snapshot().osd);
    EXPECT(dvd_vm_bridge_is_running(vm), "%s: VM exited instead of recovering", label);

    dvd_vm_bridge_stop(vm);
    dvd_vm_bridge_destroy(vm);
    spu_compositor_destroy(spu);
    cleanup_temp_dir(dir);
    printf("Missing VTS fallback (%s -> %s): OK\n", label, expected_video);
}

static void test_missing_vts_fallback(void) {
    run_missing_vts_case("with menu", true, MENU_VIDEO);
    run_missing_vts_case("no menu", false, TITLE_VIDEO);
}
/* Counts visible overlay pixels inside a button's rectangle */
static int visible_in(spu_compositor_t *spu, int x0, int y0, int x1, int y1) {
    int w = 0, h = 0;
    const uint32_t *rgba = spu_compositor_get_rgba(spu, &w, &h);
    if (!rgba) return 0;
    int n = 0;
    for (int y = y0; y < y1 && y < h; y++)
        for (int x = x0; x < x1 && x < w; x++)
            if ((rgba[y * w + x] >> 24) > 0) n++;
    return n;
}

static void test_player_adapter_recovery(void) {
    player_adapter_t a;
    player_adapter_init(&a, NULL, NULL);

    EXPECT(player_adapter_load_file(&a, "VTS_01_VIDEO.mp4", "VTS_01_VIDEO.mp4",
                                    NULL, 0, NULL, NULL, 0) == 0,
           "adapter recovery: load_file failed");
    uint64_t load_seq = player_adapter_get_seq(&a);
    player_adapter_notify_file_loaded(&a, load_seq);
    EXPECT(player_adapter_is_ready(&a), "adapter recovery: expected ready after file_loaded");
    EXPECT(!player_adapter_has_failed(&a), "adapter recovery: expected not failed after file_loaded");

    /* Buffering holds readiness; a repeated frozen timestamp must not clear it */
    player_adapter_notify_buffering(&a, load_seq, true);
    EXPECT(!player_adapter_is_ready(&a), "adapter recovery: expected not ready while buffering");
    player_adapter_notify_time_pos(&a, load_seq, 0);
    EXPECT(!player_adapter_is_ready(&a), "adapter recovery: frozen time_pos cleared buffering");

    /* Advancing playback timestamp clears buffering */
    player_adapter_notify_time_pos(&a, load_seq, 500000000LL);
    EXPECT(player_adapter_is_ready(&a), "adapter recovery: advancing time_pos did not clear buffering");

    /* A seek clears sticky buffering/failed flags and ignores stale pre-seek events */
    player_adapter_notify_buffering(&a, load_seq, true);
    player_adapter_notify_failed(&a, load_seq);
    EXPECT(player_adapter_has_failed(&a), "adapter recovery: expected failed after notify_failed");
    EXPECT(!player_adapter_is_ready(&a), "adapter recovery: expected not ready after buffering+failed");

    player_adapter_seek_exact(&a, 10000000000ULL, false);
    uint64_t seek_seq = player_adapter_get_seq(&a);
    EXPECT(seek_seq > load_seq, "adapter recovery: seek did not advance seq");
    EXPECT(!player_adapter_has_failed(&a), "adapter recovery: seek did not clear failed");
    EXPECT(player_adapter_is_seek_in_flight(&a), "adapter recovery: expected seek_in_flight");

    /* Late buffering/error notifications from before the seek must be ignored */
    player_adapter_notify_buffering(&a, load_seq, true);
    player_adapter_notify_failed(&a, load_seq);
    EXPECT(!player_adapter_has_failed(&a), "adapter recovery: stale notify_failed was not ignored");

    player_adapter_notify_seek_completed(&a, seek_seq, 10000000000LL);
    EXPECT(player_adapter_is_ready(&a), "adapter recovery: expected ready after seek_completed");
    EXPECT(!player_adapter_has_failed(&a), "adapter recovery: expected not failed after seek_completed");

    /* seek_completed also clears buffering and failed from the active command */
    player_adapter_notify_buffering(&a, seek_seq, true);
    player_adapter_notify_failed(&a, seek_seq);
    player_adapter_notify_seek_completed(&a, seek_seq, 11000000000ULL);
    EXPECT(player_adapter_is_ready(&a), "adapter recovery: seek_completed did not clear buffering");
    EXPECT(!player_adapter_has_failed(&a), "adapter recovery: seek_completed did not clear failed");

    /* file_loaded clears failed as well */
    player_adapter_notify_failed(&a, seek_seq);
    EXPECT(player_adapter_has_failed(&a), "adapter recovery: expected failed before file_loaded");
    player_adapter_notify_file_loaded(&a, load_seq);
    EXPECT(!player_adapter_has_failed(&a), "adapter recovery: file_loaded did not clear failed");

    player_adapter_destroy(&a);
    printf("Player adapter recovery: OK\n");
}

int main(int argc, char **argv) {
    const char *disc = (argc > 1) ? argv[1] : "tests/fixtures/TestDisc.tdvd";
    printf("=== DVD VM tests on %s ===\n", disc);

    spu_compositor_t *spu = spu_compositor_create();
    EXPECT(spu, "spu_compositor_create");
    dvd_vm_bridge_t *vm = dvd_vm_bridge_init(disc, NULL, spu);
    EXPECT(vm, "couldn't open %s", disc);
    dvd_vm_bridge_set_event_callback(vm, on_event, NULL);

    /* First play jumps straight to title 1 */
    EXPECT(dvd_vm_bridge_start(vm), "dvd_vm_bridge_start");
    expect_playing(TITLE_VIDEO, "first play");
    printf("First play starts title 1: OK\n");

    /* The menu key opens the root menu, with its two buttons */
    dvd_vm_bridge_menu(vm);
    expect_playing(MENU_VIDEO, "menu key");
    int one = 1, two = 2;
    EXPECT(wait_until(button_is, &one), "root menu: expected button 1 active, have %d",
           snapshot().active_button);
    EXPECT(snapshot().button_count == 2, "root menu: expected 2 buttons, have %d",
           snapshot().button_count);
    usleep(100000);
    int w = 0, h = 0;
    EXPECT(spu_compositor_get_rgba(spu, &w, &h) && w == 720 && h == 480,
           "menu overlay: expected 720x480, have %dx%d", w, h);
    /* Button rectangles from make-test-disc.sh */
    EXPECT(visible_in(spu, 100, 360, 300, 420) > 0, "menu overlay: button 1 isn't drawn");
    EXPECT(visible_in(spu, 420, 360, 620, 420) > 0, "menu overlay: button 2 isn't drawn");
    EXPECT(visible_in(spu, 0, 0, 720, 300) == 0, "menu overlay: drawn where there are no buttons");
    /* Unselected buttons are outlines; the active one is filled in */
    EXPECT(visible_in(spu, 100, 360, 300, 420) > visible_in(spu, 420, 360, 620, 420),
           "menu overlay: button 1 isn't highlighted");
    printf("Root menu shows its 2 buttons, button 1 highlighted: OK\n");

    /* Right moves to button 2; activating it plays chapter 2 (7 s in) */
    dvd_vm_bridge_right_button(vm);
    EXPECT(wait_until(button_is, &two), "right: expected button 2 active, have %d",
           snapshot().active_button);
    usleep(50000);
    EXPECT(visible_in(spu, 420, 360, 620, 420) > visible_in(spu, 100, 360, 300, 420),
           "menu overlay: highlight didn't move to button 2");
    int loads = snapshot().loads, seeks = snapshot().seeks;
    dvd_vm_bridge_activate_button(vm);
    EXPECT(wait_until(loaded_since, &loads), "activate button 2: nothing loaded");
    expect_playing(TITLE_VIDEO, "activate button 2");
    expect_position(7.0, seeks, "activate button 2 (chapter 2)");
    printf("Menu button 2 plays chapter 2: OK\n");

    /* Back to the menu, left to button 1, which plays from the start */
    dvd_vm_bridge_menu(vm);
    expect_playing(MENU_VIDEO, "menu key from title");
    EXPECT(wait_until(button_count_is, &two), "menu key from title: HLI not active");
    dvd_vm_bridge_left_button(vm);
    EXPECT(wait_until(button_is, &one), "left: expected button 1 active, have %d",
           snapshot().active_button);
    seeks = snapshot().seeks;
    dvd_vm_bridge_activate_button(vm);
    expect_playing(TITLE_VIDEO, "activate button 1");
    expect_position(0.0, seeks, "activate button 1");
    printf("Menu button 1 plays from the start: OK\n");

    /* Chapter skipping: chapters start at 0, 7 and 14 s */
    seeks = snapshot().seeks;
    dvd_vm_bridge_next_chapter(vm);
    expect_position(7.0, seeks, "next chapter");
    seeks = snapshot().seeks;
    dvd_vm_bridge_next_chapter(vm);
    expect_position(14.0, seeks, "next chapter again");
    printf("Chapter skipping: OK\n");

    /* Seeking: halfway through the 20 s title, then back 3 s */
    seeks = snapshot().seeks;
    dvd_vm_bridge_seek_fraction(vm, 0.5);
    expect_position(10.0, seeks, "seek to 50%");
    seeks = snapshot().seeks;
    dvd_vm_bridge_seek_relative(vm, -3);
    expect_position(7.0, seeks, "seek back 3 s");
    /* The timeline: to a time in the video, which must stay in the title */
    seeks = snapshot().seeks;
    dvd_vm_bridge_seek_absolute(vm, 16.0);
    expect_position(16.0, seeks, "seek to 16 s");
    seeks = snapshot().seeks;
    dvd_vm_bridge_seek_absolute(vm, 4.0);
    expect_position(4.0, seeks, "seek back to 4 s");
    printf("Seeking: OK\n");

    /* Subtitles: the disc has one subtitle track and line 21 captions, and
     * cycling offers each, then off. Done here, with most of the title still to
     * play, because the menu has no captions to offer */
    static const char *const subs_cycle[] = { "Track 1", "Closed Captions (line 21)", "Off" };
    for (int i = 0; i < 3; i++) {
        int osds = snapshot().osds;
        dvd_vm_bridge_cycle_subtitles(vm);
        EXPECT(wait_until(osd_since, &osds), "cycle subtitles: no message shown");
        EXPECT(strstr(snapshot().osd, subs_cycle[i]) != NULL,
               "cycle subtitles: press %d showed \"%s\", expected %s", i + 1, snapshot().osd, subs_cycle[i]);
    }
    printf("Subtitle cycling (track 1, closed captions, off): OK\n");

    /* Seeking past the end lands on the title's last VOBU. That lasts only a
     * moment before the disc returns to its menu, where seeks are ignored, so
     * follow it there and play the title again before testing anything else */
    seeks = snapshot().seeks;
    dvd_vm_bridge_seek_absolute(vm, 500.0);
    expect_position(19.5, seeks, "seek past the end of the title");
    expect_playing(MENU_VIDEO, "title ends after seeking past the end");
    EXPECT(wait_until(button_count_is, &two), "menu after the title: HLI not active");
    dvd_vm_bridge_left_button(vm);
    EXPECT(wait_until(button_is, &one), "menu after the title: expected button 1 active, have %d",
           snapshot().active_button);
    seeks = snapshot().seeks;
    dvd_vm_bridge_activate_button(vm);
    expect_playing(TITLE_VIDEO, "play the title again");
    expect_position(0.0, seeks, "play the title again");
    printf("Seeking past the end: OK\n");

    /* Skip: jumps to the last VOBU near the end of the title, then transitions to menu */
    seeks = snapshot().seeks;
    dvd_vm_bridge_seek_absolute(vm, 4.0);
    expect_position(4.0, seeks, "seek to 4 s before skip");
    seeks = snapshot().seeks;
    dvd_vm_bridge_skip(vm);
    expect_position(19.5, seeks, "skip to last VOBU");
    expect_playing(MENU_VIDEO, "skip reaches post-command -> menu");
    printf("Skip to end of track: OK\n");

    EXPECT(dvd_vm_bridge_is_running(vm), "VM stopped unexpectedly");
    dvd_vm_bridge_stop(vm);
    dvd_vm_bridge_destroy(vm);
    spu_compositor_destroy(spu);
    if (argc <= 1 && getenv("TINYDVD_FAST_TEST") == NULL) {
        test_bov_synthetic();
    }
    test_missing_vts_fallback();
    test_player_adapter_recovery();
    printf("All DVD VM tests passed!\n");
    return 0;
}
