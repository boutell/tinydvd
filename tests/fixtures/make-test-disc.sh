#!/usr/bin/env bash
# Builds tests/fixtures/TestDisc.tdvd, the small synthetic DVD the tests play.
# It's made entirely from generated test patterns and silence, so it can be
# committed and used in CI. The tests only need the committed .tdvd; run
# this again only to change the disc.
#
# What's on it (NTSC, 720x480):
#   First play  -> jumps to title 1
#   Root menu   -> two buttons side by side: "Play" (title 1) and
#                  "Chapter 2" (title 1, chapter 2)
#   Title 1     -> 20 s test pattern, chapters at 0, 7 and 14 s, two audio
#                  tracks, one subtitle track, returns to the root menu at
#                  the end. For checking audio/video sync, at 3.003 s (frame
#                  90) the picture flashes white for 3 frames while track 1
#                  beeps at 1 kHz and track 2 at 500 Hz; otherwise silent.
#                  Closed captions (line 21): "TEST DISC CAPTION" from 4 s,
#                  "SECOND CAPTION" from 10 s
#
# Needs ffmpeg and dvdauthor (which includes spumux):
#   macOS: brew install ffmpeg dvdauthor
#   Debian/Ubuntu: sudo apt install ffmpeg dvdauthor

set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
OUT="${ROOT_DIR}/tests/fixtures/TestDisc.tdvd"
PYTHON="${PYTHON:-python3}"

for tool in ffmpeg dvdauthor spumux; do
    command -v "$tool" >/dev/null || { echo "Error: $tool is required" >&2; exit 1; }
done

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
cd "$WORK"

ff() { ffmpeg -hide_banner -loglevel error -y "$@"; }

# Transparent 720x480 PNG with boxes drawn on it. Each argument is a
# drawbox spec; spumux wants at most 4 colors including transparent. The
# boxes are drawn on black, which is then made transparent (drawn straight
# onto a transparent canvas, they'd come out transparent too)
overlay_png() {
    local out="$1"; shift
    local filters="format=rgb24"
    for box in "$@"; do filters+=",drawbox=${box}"; done
    ff -f lavfi -i "color=c=black:s=720x480" -frames:v 1 \
       -vf "${filters},format=rgba,colorkey=black:0.01:0" "$out"
}

B1="x=100:y=360:w=200:h=60"
B2="x=420:y=360:w=200:h=60"

# --- Root menu: color bars, with the buttons as a subpicture overlay
ff -f lavfi -i "smptebars=s=720x480:r=30000/1001:d=1" \
   -f lavfi -i "anullsrc=r=48000:cl=stereo" -t 1 \
   -target ntsc-dvd -b:v 2000k -aspect 4:3 menu_bg.mpg
overlay_png menu_normal.png "${B1}:c=white:t=4" "${B2}:c=white:t=4"
overlay_png menu_highlight.png "${B1}:c=yellow:t=fill" "${B2}:c=yellow:t=fill"
overlay_png menu_select.png "${B1}:c=red:t=fill" "${B2}:c=red:t=fill"
cat > menu.xml <<'EOF'
<subpictures>
  <stream>
    <spu start="00:00:00.00" force="yes"
         image="menu_normal.png" highlight="menu_highlight.png" select="menu_select.png">
      <button name="play" x0="100" y0="360" x1="300" y1="420" right="chapter2"/>
      <button name="chapter2" x0="420" y0="360" x1="620" y1="420" left="play"/>
    </spu>
  </stream>
</subpictures>
EOF
spumux -m dvd menu.xml < menu_bg.mpg > menu.mpg 2>/dev/null

# --- Title 1: 20 s test pattern, two audio tracks, a subtitle track,
# closed captions, and a flash with beeps at the same moment. The video is
# encoded on its own first, to add the captions to it the way DVDs carry them
FLASH="between(t,3.003,3.103)"
ff -f lavfi -i "testsrc=s=720x480:r=30000/1001:d=20,drawbox=c=white:t=fill:enable='${FLASH}'" \
   -t 20 -target ntsc-dvd -b:v 1500k -aspect 4:3 -an -f mpeg2video title.m2v
"$PYTHON" "${ROOT_DIR}/tests/captions_source.py" title.m2v video 4 "TEST DISC CAPTION" 10 "SECOND CAPTION"
# Read back on its own, the video's first frame comes out one B-frame delay
# late; move it back by that, so it starts with the audio as before
DELAY="$(ffprobe -v error -f mpegvideo -show_entries frame=best_effort_timestamp_time \
         -read_intervals %+#4 -of csv=p=0 title.m2v | head -1 | tr -d ,)"
ff -fflags +genpts -itsoffset "-${DELAY}" -f mpegvideo -i title.m2v \
   -f lavfi -i "aevalsrc='if(${FLASH},0.5*sin(2*PI*1000*t),0)':s=48000:c=stereo:d=20" \
   -f lavfi -i "aevalsrc='if(${FLASH},0.5*sin(2*PI*500*t),0)':s=48000:c=stereo:d=20" \
   -map 0:v -map 1:a -map 2:a -t 20 \
   -target ntsc-dvd -c:v copy -ac 2 title_av.mpg
# (Being under 5 MB, the converter encodes this title segment by segment, as
# it does menus; the two audio tracks check that path keeps every stream)
overlay_png sub1.png "x=200:y=400:w=320:h=40:c=white:t=fill"
overlay_png sub2.png "x=200:y=400:w=320:h=40:c=white:t=fill" "x=210:y=410:w=300:h=20:c=black:t=fill"
cat > subs.xml <<'EOF'
<subpictures>
  <stream>
    <spu start="00:00:02.00" end="00:00:06.00" image="sub1.png"/>
    <spu start="00:00:09.00" end="00:00:12.00" image="sub2.png"/>
  </stream>
</subpictures>
EOF
spumux -m dvd subs.xml < title_av.mpg > title.mpg 2>/dev/null

# --- Author the disc
cat > dvd.xml <<'EOF'
<dvdauthor dest="disc">
  <vmgm>
    <fpc>jump title 1;</fpc>
    <menus>
      <pgc entry="title">
        <pre>jump titleset 1 menu;</pre>
      </pgc>
    </menus>
  </vmgm>
  <titleset>
    <menus>
      <video format="ntsc" aspect="4:3"/>
      <subpicture lang="en"/>
      <pgc entry="root">
        <button name="play">jump title 1;</button>
        <button name="chapter2">jump title 1 chapter 2;</button>
        <vob file="menu.mpg" pause="inf"/>
      </pgc>
    </menus>
    <titles>
      <video format="ntsc" aspect="4:3" caption="field1"/>
      <audio lang="en"/>
      <audio lang="fr"/>
      <subpicture lang="en"/>
      <pgc>
        <vob file="title.mpg" chapters="0,0:07,0:14"/>
        <post>call menu;</post>
      </pgc>
    </titles>
  </titleset>
</dvdauthor>
EOF
VIDEO_FORMAT=NTSC dvdauthor -x dvd.xml >/dev/null 2>dvdauthor.log || { cat dvdauthor.log >&2; exit 1; }

# --- Convert it the same way users do, at low quality since nobody watches
# it, with made-up movie details in place of an online lookup
"$PYTHON" "${ROOT_DIR}/scripts/convert-to-tinydvd.py" --skip-enrichment \
    --preset veryfast --crf 45 "disc" "converted"
cat > converted/metadata.json <<'JSON'
{
  "title": "TinyDVD Test Disc",
  "year": 2001,
  "director": "Ada Testmaker",
  "cast": "Pat Placeholder, Sam Sample",
  "genres": "Test Pattern",
  "overview": "Color bars, a test pattern, two menu buttons, a subtitle track and closed captions."
}
JSON
rm -f "$OUT"
"$PYTHON" "${ROOT_DIR}/scripts/convert-to-tinydvd.py" --skip-enrichment "converted" "$OUT"
echo "Wrote ${OUT} ($(du -h "$OUT" | cut -f1))"
