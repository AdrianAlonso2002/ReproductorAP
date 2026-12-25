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


def align_lyrics(raw_lyrics: str, segments: list[dict]) -> str:
    """
    Alinea las líneas originales de tracks.js con los segmentos/palabras detectados por Whisper.
    Conserva el texto exacto original de cada línea.
    """
    # Extraer todas las palabras con su timestamp si están disponibles
    words = []
    for seg in segments:
        if seg.get("words"):
            for w in seg["words"]:
                nw = normalize(w["word"])
                if nw:
                    words.append((nw, float(w["start"]), float(w["end"])))
        else:
            for token in normalize(seg["text"]).split():
                words.append((token, float(seg["start"]), float(seg["end"])))

    raw_lines = [l.strip() for l in raw_lyrics.splitlines() if l.strip()]
    if not raw_lines or not words:
        # Fallback: devolver los segmentos directamente si no había texto o palabras
        if segments:
            return "\n".join(f"[{format_ts(s['start'])}] {s['text'].strip()}" for s in segments if s["text"].strip())
        return raw_lyrics

    w_cursor = 0
    w_count = len(words)
    aligned = []
    last_time = 0.0

    for line in raw_lines:
        if is_section_header(line):
            continue

        line_tokens = normalize(line).split()
        if not line_tokens:
            continue

        target = " ".join(line_tokens)
        best_score = -1.0
        best_idx = w_cursor

        # Ventana de búsqueda hacia adelante desde el cursor actual
        max_start = min(w_count, w_cursor + max(18, len(line_tokens) * 5))
        for start in range(w_cursor, max_start):
            end = min(w_count, start + len(line_tokens) + 2)
            cand = " ".join(words[k][0] for k in range(start, end))
            score = difflib.SequenceMatcher(None, target, cand).ratio()
            # Penalizar ligeramente saltos largos para mantener el orden
            score -= (start - w_cursor) * 0.004
            if score > best_score:
                best_score = score
                best_idx = start

        if best_score >= 0.35 and best_idx < w_count:
            ts = max(last_time, words[best_idx][1])
            last_time = ts
            w_cursor = min(w_count - 1, best_idx + max(1, len(line_tokens) - 1))
            aligned.append(f"[{format_ts(ts)}] {line}")
        else:
            # Si no hay buen match, avanzamos suavemente
            ts = words[min(w_count - 1, w_cursor)][1] if w_cursor < w_count else last_time + 2.5
            ts = max(last_time, ts)
            last_time = ts
            aligned.append(f"[{format_ts(ts)}] {line}")

    return "\n".join(aligned)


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
        segments_gen, _info = model.transcribe(
            mp3_path,
            language=args.language,
            word_timestamps=True,
            vad_filter=True,
        )
        segments = []
        for s in segments_gen:
            segments.append({
                "start": s.start,
                "end": s.end,
                "text": s.text,
                "words": [{"word": w.word, "start": w.start, "end": w.end} for w in (s.words or [])],
            })

        synced = align_lyrics(lyrics, segments)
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
