"""선택지 B — 배경지도 없는 경로-선 이미지 렌더 (조사용 프로토타입, 2026-11-22).

run_tracks.points(실제 러닝 GPS 트랙)만으로 card(780×580)·thumb(320×320) PNG를 그린다.
배경 타일 없음 → 타일 프로바이더 약관·비용·네트워크 무관(§2 저장 리스크 회피). 라이트 1종.

- DB는 **읽기 전용**(run_tracks.points select만). 애플리케이션 코드 불변.
- 출발·도착 **200m 클리핑**(집 위치 노출 완화) 적용 후 렌더.
- 건당 렌더 시간·파일 크기 실측 출력. 샘플 PNG는 커밋하지 않는다(--out-dir로 repo 밖에 저장).

사용: python scripts/run_map_image/render_line.py [run_id ...] --out-dir <dir>
      (run_id 생략 시 포인트 많은 트랙 2건 자동 선택)
"""
from __future__ import annotations

import argparse
import math
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

import matplotlib  # noqa: E402

matplotlib.use("Agg")  # 무헤드 렌더
import matplotlib.pyplot as plt  # noqa: E402

from app.core.supabase_client import get_supabase_admin  # noqa: E402

CLIP_M = 200.0            # 출발·도착 클리핑 반경(m)
LINE_COLOR = "#FF5A1F"    # 라이트 테마 경로색(주황)
BG = "#FFFFFF"
START_COLOR = "#17B26A"   # 클리핑된 시작점
END_COLOR = "#F04438"     # 클리핑된 종료점


def _haversine(a, b) -> float:
    R = 6371000.0
    la1, lo1, la2, lo2 = map(math.radians, (a["lat"], a["lng"], b["lat"], b["lng"]))
    dla, dlo = la2 - la1, lo2 - lo1
    h = math.sin(dla / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin(dlo / 2) ** 2
    return 2 * R * math.asin(math.sqrt(h))


def clip_endpoints(pts: list[dict], radius_m: float = CLIP_M) -> list[dict]:
    """양 끝에서 누적거리 radius_m 미만 구간을 절삭(집 위치 완화). 최소 2점 보존."""
    if len(pts) < 4:
        return pts
    i, acc = 0, 0.0
    while i < len(pts) - 2 and acc < radius_m:
        acc += _haversine(pts[i], pts[i + 1])
        i += 1
    j, acc = len(pts) - 1, 0.0
    while j > i + 1 and acc < radius_m:
        acc += _haversine(pts[j], pts[j - 1])
        j -= 1
    return pts[i:j + 1]


def _project(pts: list[dict]):
    """등거리 근사 투영(중심 위도 기준 m). 경로 형상 보존용."""
    lat0 = sum(p["lat"] for p in pts) / len(pts)
    k = math.cos(math.radians(lat0))
    xs = [p["lng"] * k * 111320.0 for p in pts]
    ys = [p["lat"] * 110540.0 for p in pts]
    return xs, ys


def render_line(pts: list[dict], px_w: int, px_h: int, out_path: str,
                line_w: float, marker_sz: float) -> None:
    xs, ys = _project(pts)
    dpi = 100
    fig = plt.figure(figsize=(px_w / dpi, px_h / dpi), dpi=dpi)
    ax = fig.add_axes([0, 0, 1, 1])  # 여백 0 — 캔버스 가득
    ax.set_facecolor(BG)
    fig.patch.set_facecolor(BG)
    ax.plot(xs, ys, color=LINE_COLOR, linewidth=line_w,
            solid_capstyle="round", solid_joinstyle="round")
    ax.plot(xs[0], ys[0], "o", color=START_COLOR, markersize=marker_sz, zorder=3)
    ax.plot(xs[-1], ys[-1], "o", color=END_COLOR, markersize=marker_sz, zorder=3)
    # 형상비 보존 + 여백(bbox의 8% 패딩)
    ax.set_aspect("equal")
    dx, dy = max(xs) - min(xs), max(ys) - min(ys)
    pad = max(dx, dy, 1.0) * 0.08
    cx, cy = (max(xs) + min(xs)) / 2, (max(ys) + min(ys)) / 2
    half = max(dx, dy) / 2 + pad
    # 캔버스 종횡비에 맞춰 뷰포트 확장(letterbox 없이 중앙 정렬)
    ar = px_w / px_h
    hx = half * ar if ar >= 1 else half
    hy = half if ar >= 1 else half / ar
    ax.set_xlim(cx - hx, cx + hx)
    ax.set_ylim(cy - hy, cy + hy)
    ax.axis("off")
    fig.savefig(out_path, dpi=dpi, facecolor=BG)
    plt.close(fig)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("run_ids", nargs="*", help="렌더할 run_id(생략 시 자동 2건)")
    ap.add_argument("--out-dir", default=os.path.join(os.path.dirname(__file__), "out"))
    args = ap.parse_args()
    os.makedirs(args.out_dir, exist_ok=True)
    sb = get_supabase_admin()

    run_ids = args.run_ids
    if not run_ids:  # 포인트 많은 트랙 2건 자동 선택
        rows = sb.table("run_tracks").select("run_id,points").limit(500).execute().data
        cand = sorted(((len(r["points"]), r["run_id"]) for r in rows
                       if r.get("points") and len(r["points"]) >= 40), reverse=True)
        run_ids = [rid for _, rid in cand[:2]]

    print(f"{'run_id':38} {'pts':>5} {'clip':>5} {'card_ms':>8} {'thumb_ms':>9} "
          f"{'card_KB':>8} {'thumb_KB':>9}")
    for rid in run_ids:
        row = sb.table("run_tracks").select("points").eq("run_id", rid).single().execute().data
        pts = row["points"]
        clipped = clip_endpoints(pts, CLIP_M)
        card = os.path.join(args.out_dir, f"{rid}_card.png")
        thumb = os.path.join(args.out_dir, f"{rid}_thumb.png")
        t0 = time.perf_counter()
        render_line(clipped, 780, 580, card, line_w=4.0, marker_sz=7.0)
        t1 = time.perf_counter()
        render_line(clipped, 320, 320, thumb, line_w=3.0, marker_sz=5.0)
        t2 = time.perf_counter()
        ck = os.path.getsize(card) / 1024
        tk = os.path.getsize(thumb) / 1024
        print(f"{rid:38} {len(pts):>5} {len(clipped):>5} {(t1-t0)*1000:>8.1f} "
              f"{(t2-t1)*1000:>9.1f} {ck:>8.1f} {tk:>9.1f}")
        print(f"   → {card}")
        print(f"   → {thumb}")


if __name__ == "__main__":
    main()
