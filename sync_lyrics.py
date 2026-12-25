"""
sync_lyrics.py — Sincroniza automáticamente las letras de tracks.js con marcas LRC [mm:ss.xx]
usando faster-whisper (local, sin subir tus canciones a ningún servidor).

Uso:
  python sync_lyrics.py              # procesa solo canciones sin marcas LRC
  python sync_lyrics.py --force      # vuelve a procesar todas
  python sync_lyrics.py --limit 3    # procesa solo las primeras 3 (prueba)
  python sync_lyrics.py --model small
"""

import argparse
import difflib
import os
import re
import sys
import unicodedata
from pathlib import Path

ROOT = Path(__file__).resolve().parent
TRACKS_PATH = ROOT / "tracks.js"
LRC_RE = re.compile(r"^\s*\[\d{1,2}:\d{2}(?:\.\d{1,3})?\]", re.MULTILINE)


def normalize(text: str) -> str:
    text = text.lower().strip()
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = re.sub(r"[^a-z0-9\s]", "", text)
    return re.sub(r"\s+", " ", text).strip()


def format_ts(seconds: float) -> str:
    seconds = max(0.0, float(seconds))
    mins = int(seconds // 60)
    secs = seconds - mins * 60
    return f"{mins:02d}:{secs:05.2f}"


def is_section_header(line: str) -> bool:
    s = line.strip()
    if s.startswith("[") and s.endswith("]") and len(s) <= 36:
        return True
    if (
        s.startswith("(")
        and s.endswith(")")
        and len(s) <= 36
        and re.search(r"verse|verso|coro|estribillo|chorus|bridge|puente|intro|outro", s, re.I)
    ):
        return True
    return False


def strip_lrc_prefix(line: str) -> str:
    return re.sub(r"^\s*\[\d{1,2}:\d{2}(?:\.\d{1,3})?\]\s*", "", line).strip()


def align_lyrics(raw_lyrics: str, segments: list[dict], duration: float = 0.0) -> str:
    """
    Alineación en DOS PASADAS:
    1) Busca anclas de alta confianza entre cada línea original y las palabras de Whisper.
    2) Interpola suavemente las líneas sin ancla fiable entre los anclajes vecinos
       (evita saltos gigantes como 00:34 -> 00:58 cuando el beat tapa la voz).
    """
    words = []
    for seg in segments:
        if seg.get("words"):
            for w in seg["words"]:
                nw = normalize(w["word"])
                if nw:
                    words.append((nw, float(w["start"]), float(w["end"])))
        else:
            tokens = normalize(seg["text"]).split()
            if not tokens:
                continue
            seg_dur = max(0.2, float(seg["end"]) - float(seg["start"]))
            step = seg_dur / len(tokens)
            for idx, token in enumerate(tokens):
                t0 = float(seg["start"]) + idx * step
                words.append((token, t0, t0 + step))

    clean_lines = []
    for l in raw_lyrics.splitlines():
        s = strip_lrc_prefix(l)
        if s and not is_section_header(s):
            clean_lines.append(s)

    if not clean_lines:
        return raw_lyrics
    if not words:
        dur = duration if duration > 0 else len(clean_lines) * 3.0
        step = dur / len(clean_lines)
        return "\n".join(f"[{format_ts(i * step)}] {line}" for i, line in enumerate(clean_lines))

    # --- PASADA 1: búsqueda de anclas ---
    n = len(clean_lines)
    anchors: list[float | None] = [None] * n
    w_cursor = 0
    w_count = len(words)

    for i, line in enumerate(clean_lines):
        line_tokens = normalize(line).split()
        if not line_tokens:
            continue

        target = " ".join(line_tokens)
        best_score = -1.0
        best_raw = 0.0
        best_idx = w_cursor

        # Ventana más contenida para evitar saltar a un estribillo posterior
        max_start = min(w_count, w_cursor + max(14, len(line_tokens) * 3))
        for start in range(w_cursor, max_start):
            end = min(w_count, start + len(line_tokens) + 1)
            cand = " ".join(words[k][0] for k in range(start, end))
            raw_ratio = difflib.SequenceMatcher(None, target, cand).ratio()
            # Penalización suave por distancia del cursor
            score = raw_ratio - (start - w_cursor) * 0.006
            if score > best_score:
                best_score = score
                best_raw = raw_ratio
                best_idx = start

        # Solo aceptamos como ancla real si el parecido es bueno (>= 0.52)
        if best_raw >= 0.52 and best_idx < w_count:
            anchors[i] = words[best_idx][1]
            w_cursor = min(w_count - 1, best_idx + max(1, len(line_tokens) - 1))

    # --- PASADA 2: interpolación de huecos y suavizado ---
    first_t = words[0][1]
    last_t = words[-1][2] if words[-1][2] > first_t else (duration or first_t + n * 2.5)

    # Asegurar monotonía estricta en anclas
    prev_anchor = -1.0
    for i in range(n):
        if anchors[i] is not None:
            if anchors[i] < prev_anchor:
                anchors[i] = None
            else:
                prev_anchor = anchors[i]

    # Rellenar extremos si faltan
    first_idx = next((i for i, a in enumerate(anchors) if a is not None), None)
    if first_idx is None:
        step = max(1.0, (last_t - first_t) / n)
        return "\n".join(f"[{format_ts(first_t + i * step)}] {line}" for i, line in enumerate(clean_lines))

    # Interpolar entre pares de anclas conocidas
    known = [i for i, a in enumerate(anchors) if a is not None]
    times = list(anchors)

    # Antes del primer ancla
    fi = known[0]
    if fi > 0:
        span = max(0.0, times[fi] - first_t)
        est_start = max(0.0, times[fi] - min(span, fi * 3.0))
        step = (times[fi] - est_start) / fi if fi else 0
        for i in range(fi):
            times[i] = est_start + i * step

    # Entre anclas
    for a_idx, b_idx in zip(known, known[1:]):
        gap = b_idx - a_idx
        if gap > 1:
            t0, t1 = times[a_idx], times[b_idx]
            step = (t1 - t0) / gap
            for k in range(1, gap):
                times[a_idx + k] = t0 + k * step

    # Después del último ancla
    li = known[-1]
    if li < n - 1:
        rem = (n - 1) - li
        span = max(rem * 2.0, last_t - times[li])
        step = min(4.5, span / rem)
        for k in range(1, rem + 1):
            times[li + k] = times[li] + k * step

    # Evitar tiempos exactamente iguales en líneas seguidas
    out = []
    prev_t = -1.0
    for i, line in enumerate(clean_lines):
        t = max(0.0, float(times[i]))
        if t <= prev_t:
            t = prev_t + 0.35
        prev_t = t
        out.append(f"[{format_ts(t)}] {line}")

    return "\n".join(out)


def find_track_blocks(js_text: str) -> list[tuple[int, int, str, str]]:
    """
    Devuelve lista de (lyrics_start, lyrics_end, src_path, lyrics_text)
    para cada objeto en tracks.js.
    """
    results = []
    # Cada bloque tiene "src": "..." y "lyrics": `...`
    src_pattern = re.compile(r'"src"\s*:\s*"([^"]+)"')
    lyrics_pattern = re.compile(r'"lyrics"\s*:\s*`([\s\S]*?)`')

    src_matches = list(src_pattern.finditer(js_text))
    for i, sm in enumerate(src_matches):
        block_start = sm.start()
        block_end = src_matches[i + 1].start() if i + 1 < len(src_matches) else len(js_text)
        lm = lyrics_pattern.search(js_text, block_start, block_end)
        if lm:
            results.append((lm.start(1), lm.end(1), sm.group(1), lm.group(1)))
    return results


def main():
    parser = argparse.ArgumentParser(description="Sincroniza letras de tracks.js con faster-whisper.")
    parser.add_argument("--model", default="small", help="Modelo Whisper: tiny, base, small, medium (defecto: small)")
    parser.add_argument("--language", default="es", help="Idioma (defecto: es)")
    parser.add_argument("--force", action="store_true", help="Reprocesar incluso las que ya tienen [mm:ss.xx]")
    parser.add_argument("--limit", type=int, default=0, help="Número máximo de canciones a procesar (0 = todas)")
    args = parser.parse_args()

    try:
        import av
        _orig_av_open = av.open
        def _patched_av_open(*a, **kw):
            kw.pop("metadata_errors", None)
            return _orig_av_open(*a, **kw)
        av.open = _patched_av_open
    except Exception:
        pass

    try:
        from faster_whisper import WhisperModel
    except ImportError:
        print("Error: falta faster-whisper. Instala con: pip install faster-whisper")
        sys.exit(1)

    if not TRACKS_PATH.exists():
        print(f"Error: no se encontró {TRACKS_PATH}")
        sys.exit(1)

    js_text = TRACKS_PATH.read_text(encoding="utf-8")
    blocks = find_track_blocks(js_text)
    print(f"Encontradas {len(blocks)} canciones en tracks.js.")

    to_process = []
    for start, end, src, lyrics in blocks:
        if not args.force and LRC_RE.search(lyrics):
            continue
        mp3 = ROOT / src
        if not mp3.exists():
            print(f"  [SKIP] No existe {src}")
            continue
        if not lyrics.strip() or lyrics.strip().lower() == "sin letra.":
            continue
        to_process.append((start, end, src, lyrics))

    if args.limit > 0:
        to_process = to_process[: args.limit]

    if not to_process:
        print("No hay canciones pendientes de sincronizar.")
        return

    print(f"Cargando modelo faster-whisper '{args.model}' (primera vez descarga el modelo)...")
    model = WhisperModel(args.model, device="cpu", compute_type="int8")

    # Aplicamos reemplazos de atrás hacia adelante para no desplazar índices
    replacements = []
    for i, (start, end, src, lyrics) in enumerate(to_process, 1):
        print(f"[{i}/{len(to_process)}] Analizando {src}...")
        mp3_path = str(ROOT / src)
        clean_prompt = " ".join(strip_lrc_prefix(l) for l in lyrics.splitlines()[:8] if l.strip())[:220]
        segments_gen, info = model.transcribe(
            mp3_path,
            language=args.language,
            word_timestamps=True,
            vad_filter=False,
            condition_on_previous_text=False,
            initial_prompt=clean_prompt or None,
        )
        segments = []
        for s in segments_gen:
            segments.append({
                "start": s.start,
                "end": s.end,
                "text": s.text,
                "words": [{"word": w.word, "start": w.start, "end": w.end} for w in (s.words or [])],
            })

        duration = getattr(info, "duration", 0.0) or 0.0
        synced = align_lyrics(lyrics, segments, duration=duration)
        replacements.append((start, end, synced))
        print(f"    -> {len(synced.splitlines())} líneas sincronizadas.")

    new_text = js_text
    for start, end, synced in sorted(replacements, key=lambda x: x[0], reverse=True):
        safe_synced = synced.replace("`", "\\`")
        new_text = new_text[:start] + safe_synced + new_text[end:]

    TRACKS_PATH.write_text(new_text, encoding="utf-8")
    print(f"\nListo. Actualizado {TRACKS_PATH.name} con {len(replacements)} canciones sincronizadas.")


if __name__ == "__main__":
    main()
