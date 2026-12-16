# -*- coding: utf-8 -*-
"""subtitles —— 自动生成字幕（SRT / VTT），可选压制成硬字幕，可选双语（配合 translate 阶段）。

这就是你说的「导入一部美剧自动生成字幕」：跑一次 analyze 或 subtitles 任务，
字幕就出现在项目里，可直接下载 / 直接压片。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

from ..core.registry import register_stage
from ..core.stages import Stage, StageContext
from ..core.zh import to_simplified


@register_stage
class SubtitlesStage(Stage):
    name = "subtitles"
    label = "生成字幕"
    description = "把逐句时间轴导出为 SRT/VTT（有译文时自动输出双语）"
    requires = ("transcript",)
    produces = "subtitles_srt"

    def run(self, ctx: StageContext) -> Dict[str, Any]:
        segs = ctx.segments()
        if not segs:
            raise RuntimeError("没有句子可供生成字幕")
        translation: Dict[str, str] = ctx.load_json("translation", {}) or {}
        bilingual = bool(translation) and ctx.params.get("bilingual", True)

        cues: List[Dict[str, Any]] = []
        for s in segs:
            # 主板文字也可能带繁体（中文视频的转写直接来自 ASR），这里同样归一。
            text = to_simplified((s.get("text") or "").strip())
            # 最后一道保险：译文落地成字幕前再转一次简体。
            # 老项目里已经存着繁体 translation.json，重跑字幕也会被这里纠正。
            zh = to_simplified((translation.get(str(s.get("idx"))) or "").strip())
            if bilingual and zh:
                text = f"{text}\n{zh}"
            cues.append({"start": float(s["start"]), "end": float(s["end"]), "text": text})

        srt = to_srt(cues)
        vtt = to_vtt(cues)
        srt_path = ctx.artifact_path("subtitles", "subtitle.srt")
        srt_path.write_text(srt, encoding="utf-8")
        vtt_path = ctx.artifact_path("subtitles", "subtitle.vtt")
        vtt_path.write_text(vtt, encoding="utf-8")

        from .. import db

        db.put_artifact(ctx.project_id, "subtitles_srt", str(srt_path), kind="subtitle",
                        meta={"cues": len(cues), "bilingual": bilingual})
        db.put_artifact(ctx.project_id, "subtitles_vtt", str(vtt_path), kind="subtitle",
                        meta={"cues": len(cues), "bilingual": bilingual})
        ctx.set_progress(100, f"字幕完成：{len(cues)} 条{'（双语）' if bilingual else ''}")
        return {"cues": len(cues), "srt": str(srt_path), "vtt": str(vtt_path), "bilingual": bilingual}


@register_stage
class BurnSubtitleStage(Stage):
    name = "burn"
    label = "压制硬字幕"
    description = "用 ffmpeg 把字幕烧进画面，导出一个可直接分发的 mp4（耗时较长）"
    requires = ("media_file", "subtitles_srt")
    produces = "video_hardsub"
    optional = False

    def run(self, ctx: StageContext) -> Dict[str, Any]:
        from ..core.media import burn_subtitles

        srt = ctx.artifact_file("subtitles_srt")
        src = ctx.media_path
        if not srt or not src:
            raise RuntimeError("缺少媒体或字幕文件")
        out = ctx.artifact_path("video_hardsub", "with_subtitles.mp4")
        ctx.set_progress(5, "开始压制（视频越长越慢，可以先去干别的）")
        burn_subtitles(src, srt, out, font_size=int(ctx.params.get("font_size", 22)))
        db_meta = {"size": out.stat().st_size}
        from .. import db

        db.put_artifact(ctx.project_id, "video_hardsub", str(out), kind="video", meta=db_meta)
        ctx.set_progress(100, "压制完成")
        return {"video": str(out), **db_meta}


# --------------------------------------------------------------------------
def _fmt(seconds: float, sep: str = ",") -> str:
    """秒 → SRT/VTT 时间戳。

    先把整段时间四舍五入到毫秒、再按毫秒拆分，避免 59.9996s 这类边界
    被拆成 ``00:00:60,000``（旧实现只在秒上 +1，没有向分/时进位）的非法时间戳。
    """
    total_ms = int(round(max(0.0, float(seconds)) * 1000))
    h, rem = divmod(total_ms, 3_600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1_000)
    return f"{h:02d}:{m:02d}:{s:02d}{sep}{ms:03d}"


def _glue_marks(tokens: List[str]) -> List[str]:
    """把附着在前一个字符上的组合记号粘回去，换行时不把字形拆开。

    正则按码点切 token：ZWJ（\\u200d）连写的家族 emoji、带声调的 e + U+0301、
    👍 + 肤色修饰符都会被拆成多个 token。只按长度断行，就会在家族 emoji
    中间换行，甚至产出一行只有不可见 ZWJ 的「空行」。
    """
    import unicodedata

    glued: List[str] = []
    for tok in tokens:
        attached = (
            tok[0] == "\u200d"
            or tok[0] in "\ufe0e\ufe0f"
            or unicodedata.combining(tok[0]) != 0
            or 0x1F3FB <= ord(tok[0]) <= 0x1F3FF
        )
        # 前一个 token 以 ZWJ 结尾时，后一个字符也是同一个字形的一部分。
        if glued and (attached or glued[-1].endswith("\u200d")):
            glued[-1] += tok
        else:
            glued.append(tok)
    return glued


def _wrap(text: str, limit: int = 42, max_lines: int = 2) -> str:
    """字幕换行：按目标行宽切分，**绝不丢字**（宁可 3 行也不能吃掉句子尾巴）。

    中英混排都能处理：英文按词切，中文按字切。
    """
    import math
    import re

    token_re = re.compile(r"[A-Za-z0-9'’\-]+|\s+|.", re.S)
    lines: List[str] = []
    for raw in str(text).split("\n"):
        raw = raw.strip()
        if not raw:
            continue
        # 目标每行长度：让总行数尽量等于 max_lines，但不超过 limit、不小于 12
        per = int(min(limit, max(12, math.ceil(len(raw) / max(1, max_lines)))))
        cur = ""
        for tok in _glue_marks(token_re.findall(raw)):
            if tok.isspace():
                if cur:
                    cur += " " if not cur.endswith(" ") else ""
                continue
            if cur and len(cur.rstrip()) + len(tok) > per:
                lines.append(cur.rstrip())
                cur = ""
            cur += tok
        if cur.strip():
            lines.append(cur.rstrip())
    return "\n".join(lines)


def _cue_bounds(cue: Dict[str, Any]) -> "tuple[float, float]":
    """cue 的起止秒数：起点先夹到 0，再保证最短 0.4s。

    顺序很重要：先给负数起点算 end 的话，``-5 → -4.6`` 两个值都会被 ``_fmt``
    夹成 0，写出一条 ``00:00:00,000 --> 00:00:00,000`` 的零时长 cue。
    """
    start = max(0.0, float(cue["start"]))
    end = max(float(cue["end"]), start + 0.4)
    return start, end


def to_srt(cues: List[Dict[str, Any]]) -> str:
    out: List[str] = []
    n = 0
    for c in cues:
        text = _wrap(str(c.get("text", ""))).strip()
        # 没有文字的 cue（纯静音 / 音乐段）没有意义，写进去反而让播放器闪空白。
        if not text:
            continue
        n += 1
        start, end = _cue_bounds(c)
        out.append(str(n))
        out.append(f"{_fmt(start)} --> {_fmt(end)}")
        out.append(text)
        out.append("")
    return "\n".join(out)


def to_vtt(cues: List[Dict[str, Any]]) -> str:
    out: List[str] = ["WEBVTT", ""]
    for c in cues:
        text = _wrap(str(c.get("text", ""))).strip()
        if not text:
            continue
        start, end = _cue_bounds(c)
        out.append(f"{_fmt(start, '.')} --> {_fmt(end, '.')}")
        out.append(text)
        out.append("")
    return "\n".join(out)
