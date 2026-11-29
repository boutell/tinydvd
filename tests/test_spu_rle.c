#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <assert.h>
#include "spu_compositor.h"

/* Build a minimal 720x480 SPU packet filling rows 0..3 cols 0..7 with pixel=1. */
static size_t build_test_spu_packet(uint8_t *buf, size_t cap, bool forced) {
    memset(buf, 0, cap);
    /* Top field (rows 0, 2) at offset 4: 2 lines * 1 byte (8 pixels color 1 = 0x21) */
    buf[4] = 0x21;
    buf[5] = 0x21;
    /* Bottom field (rows 1, 3) at offset 6 */
    buf[6] = 0x21;
    buf[7] = 0x21;

    uint16_t dcsq = 8;
    size_t p = dcsq;
    buf[p++] = 0x00; buf[p++] = 0x00; /* dcsq_stm = 0 */
    buf[p++] = (uint8_t)(dcsq >> 8); buf[p++] = (uint8_t)(dcsq & 0xFF);
    buf[p++] = forced ? 0x00 : 0x01;  /* FSTA_DSP vs STA_DSP */
    buf[p++] = 0x03; buf[p++] = 0x32; buf[p++] = 0x10; /* SET_COLOR */
    buf[p++] = 0x04; buf[p++] = 0xFF; buf[p++] = 0xF0; /* SET_CONTR: c1..c3=15, c0=0 */
    /* SET_DAREA: col 0..7, row 0..3 */
    buf[p++] = 0x05;
    buf[p++] = 0x00; buf[p++] = 0x00; buf[p++] = 0x07;
    buf[p++] = 0x00; buf[p++] = 0x00; buf[p++] = 0x03;
    /* SET_DSPXA: top=4, btm=6 */
    buf[p++] = 0x06;
    buf[p++] = 0x00; buf[p++] = 0x04;
    buf[p++] = 0x00; buf[p++] = 0x06;
    buf[p++] = 0xFF; /* CMD_END */

    buf[0] = (uint8_t)(p >> 8);
    buf[1] = (uint8_t)(p & 0xFF);
    buf[2] = (uint8_t)(dcsq >> 8);
    buf[3] = (uint8_t)(dcsq & 0xFF);
    return p;
}

int main(void) {
    printf("=== Running SPU Compositor Tests ===\n");

    spu_compositor_t *spu = spu_compositor_create();
    assert(spu != NULL);

    int w = 0, h = 0;
    const uint32_t *rgba = spu_compositor_get_rgba(spu, &w, &h);
    assert(rgba != NULL);
    assert(w == SPU_WIDTH);
    assert(h == SPU_HEIGHT);

    /* Test CLUT update with custom palette */
    uint32_t test_clut[16];
    for (int i = 0; i < 16; i++) {
        test_clut[i] = ((uint32_t)(i * 15) << 16) | (128 << 8) | 128; /* Grayscale in DVD YUV */
    }
    spu_compositor_set_clut(spu, test_clut);

    /* Test highlight rect and palette */
    printf("Testing button highlight activation... ");
    /* Highlight box from (100, 100) to (200, 150) */
    uint32_t hl_palette = 0x12340FFFU; /* col3=1,col2=2,col1=3,col0=4, full contrast on 3..1 */
    spu_compositor_set_highlight(spu, 100, 100, 200, 150, hl_palette);

    rgba = spu_compositor_get_rgba(spu, &w, &h);
    /* In the fallback highlight border, border pixels must be non-zero */
    uint32_t border_pixel = rgba[100 * SPU_WIDTH + 100];
    assert((border_pixel >> 24) > 0); /* Has alpha */
    printf("OK\n");

    /* Clear highlight */
    printf("Testing clear highlight... ");
    spu_compositor_clear_highlight(spu);
    rgba = spu_compositor_get_rgba(spu, &w, &h);
    assert(rgba[100 * SPU_WIDTH + 100] == 0);
    printf("OK\n");

    /* PAL: a 576-line frame, with a button below NTSC's last line */
    printf("Testing PAL frame height... ");
    spu_compositor_set_frame_height(spu, SPU_PAL_HEIGHT);
    assert(spu_compositor_get_frame_height(spu) == SPU_PAL_HEIGHT);
    spu_compositor_set_highlight(spu, 100, 500, 200, 560, hl_palette);
    rgba = spu_compositor_get_rgba(spu, &w, &h);
    assert(h == SPU_PAL_HEIGHT);
    assert((rgba[500 * SPU_WIDTH + 100] >> 24) > 0);
    spu_compositor_clear_highlight(spu);
    rgba = spu_compositor_get_rgba(spu, &w, &h);
    assert(rgba[500 * SPU_WIDTH + 100] == 0);
    /* Anything else is treated as NTSC */
    spu_compositor_set_frame_height(spu, 1234);
    assert(spu_compositor_get_frame_height(spu) == SPU_HEIGHT);
    printf("OK\n");

    /* A malformed subpicture whose two command blocks link to each other
     * must be parsed once, not forever */
    printf("Testing looping command-block chain... ");
    {
        uint8_t unit[24] = {0};
        unit[0] = 0; unit[1] = sizeof(unit);   /* total size */
        unit[2] = 0; unit[3] = 8;              /* first command block at 8 */
        unit[8] = 0; unit[9] = 0;              /* block A: delay 0 */
        unit[10] = 0; unit[11] = 16;           /*          next -> block B */
        unit[12] = 0xFF;                       /*          end of commands */
        unit[16] = 0; unit[17] = 0;            /* block B: delay 0 */
        unit[18] = 0; unit[19] = 8;            /*          next -> block A again */
        unit[20] = 0xFF;
        spu_compositor_feed_spu_data(spu, unit, sizeof(unit), 0);
    }
    printf("OK\n");

    printf("Testing forced-only SPU filtering and bitmap-present highlight fallback... ");
    {
        uint8_t pkt[64];
        size_t plen = build_test_spu_packet(pkt, sizeof(pkt), false); /* STA_DSP */

        spu_compositor_clear(spu);
        spu_compositor_set_forced_only(spu, true);
        spu_compositor_feed_spu_data(spu, pkt, plen, 0);
        rgba = spu_compositor_get_rgba(spu, &w, &h);
        assert((rgba[0 * SPU_WIDTH + 0] >> 24) == 0); /* STA_DSP ignored in forced-only mode */

        plen = build_test_spu_packet(pkt, sizeof(pkt), true); /* FSTA_DSP */
        spu_compositor_feed_spu_data(spu, pkt, plen, 0);
        rgba = spu_compositor_get_rgba(spu, &w, &h);
        assert((rgba[0 * SPU_WIDTH + 0] >> 24) > 0); /* FSTA_DSP displayed */

        /* Zero-contrast highlight over a loaded SPU bitmap must not draw a fallback border */
        spu_compositor_set_highlight(spu, 100, 100, 200, 150, 0x12340000U);
        rgba = spu_compositor_get_rgba(spu, &w, &h);
        assert((rgba[100 * SPU_WIDTH + 100] >> 24) == 0);
        spu_compositor_clear_highlight(spu);

        /* Turning off forced-only allows normal STA_DSP subtitles */
        spu_compositor_set_forced_only(spu, false);
        plen = build_test_spu_packet(pkt, sizeof(pkt), false);
        spu_compositor_clear(spu);
        spu_compositor_feed_spu_data(spu, pkt, plen, 0);
        rgba = spu_compositor_get_rgba(spu, &w, &h);
        assert((rgba[0 * SPU_WIDTH + 0] >> 24) > 0);
    }
    printf("OK\n");

    spu_compositor_destroy(spu);
    printf("All SPU Compositor tests passed!\n");
    return 0;
}
