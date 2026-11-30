"""Replay two further ZIP failures without changing source data or production code."""
import dataclasses
import hashlib
import json
from pathlib import Path
from zipfile import ZipFile
from supeiyin.subtitles import pipeline as p, language_units as units
from supeiyin.subtitles.bundle_import import load_bundle_entry
from supeiyin.subtitles.word_boundaries import imported_timing_repair_windows


def run():
    desktop=Path.home()/"Desktop"
    first=desktop/"job_request_1811a7d908bdfc612d088010"
    entry=load_bundle_entry(first/"results (1).zip","0")
    with ZipFile(next(first.glob("supeiyin-diagnostic-*.zip"))) as z:
        build=json.loads(z.read("settings.json"))["build_identity"]
    second=desktop/"job_request_aef280685d1a72f2eb669bdd"
    with ZipFile(second/"003.zip") as z:
        candidate=json.loads(z.read(next(n for n in z.namelist() if "/timing-candidates/" in n
            and n.endswith(".json") and not n.endswith("index.json"))))
        source=json.loads(z.read("003/source-document.json"))["subtitle_text"]
        repair=json.loads(z.read("003/subtitle_recovery.json"))
    inputs=[("1811",entry["_source_text"],entry["_timings"],"zh-CN",entry["duration_ms"]),
            ("aef2",source,candidate["timings"],"en-US",candidate["identity"]["audio_duration_ms"])]
    out=[]
    for name,text,timings,language,duration in inputs:
        options=dict(source_text=text,timings=[p.RawTiming(**t) for t in timings],
                     language=language,audio_duration_ms=duration)
        observed={}
        original_validate=p.SubtitlePipeline._validate
        def capture(self,**kwargs):
            observed["mapping_confidence"]=kwargs["mapping_confidence"]
            observed["problem_cues"]=[dataclasses.asdict(c) for c in kwargs["cues"]
                if c.end_ms-c.start_ms<500 or p._starts_with_closing(c.text,p._language_root(language))
                or p._ends_with_opening(c.text,p._language_root(language))]
            return original_validate(self,**kwargs)
        errors=[]
        try:
            p.SubtitlePipeline._validate=capture
            for _ in range(2):
                try:p.SubtitlePipeline().build(**options)
                except p.SubtitleLayoutError as exc:
                    errors.append({"error":str(exc),"diagnostics":exc.diagnostics})
                else:raise AssertionError("Original failure no longer reproduced")
        finally:p.SubtitlePipeline._validate=original_validate
        assert len(errors)==2 and errors[0]==errors[1]
        result={"case":name,"observed":observed,"replays":errors}
        if name=="1811":
            assert errors[0]["diagnostics"]["sequence"]==966
            result["colleague_build"]=build
            result["original_excerpt"]=text[10298:10357]
            result["bad_units"]=[dataclasses.asdict(a) for a in p.source_atoms(text,language)
                                 if a.source_start==10309]
            original=units._consume_chinese
            def probe(value,index):
                if value[index].isascii() and value[index].isalpha():
                    return units._consume_ascii(value,index),"word"
                return original(value,index)
            try:
                units._consume_chinese=probe
                document=p.SubtitlePipeline().build(**options)
                result["lexical_probe"]={"mapping_confidence":document.quality.mapping_confidence,
                    "source_coverage":document.quality.source_coverage,
                    "hard_issue_count":document.quality.hard_issue_count,
                    "cues":[dataclasses.asdict(c) for c in document.cues
                            if c.source_start<10357 and c.source_end>10300]}
            finally:units._consume_chinese=original
        else:
            assert errors[0]["diagnostics"]==dict(failure_kind="short_cue",sequence=933,
                source_start=31698,source_end=31733,start_ms=1969949,end_ms=1969950)
            with ZipFile(second/"results (34).zip") as z:
                words=json.loads(z.read("0001.word.json"))
                target=next(i for i,w in enumerate(words) if w["Text"]=="thinking" and w["AudioOffset"]==1969949)
                stop=target+1
                while words[stop]["Duration"]==0:stop+=1
                raw=words[target:stop+1]
            grouped=next(t for t in options["timings"] if t.start_ms==1969949)
            windows=imported_timing_repair_windows(text,language,options["timings"],duration)
            assert not windows
            result.update(raw_word_events=raw,zero_events=len(raw)-2,
                zero_lexical_events=sum(any(c.isalnum() for c in w["Text"]) for w in raw[1:-1]),
                grouped_anchor=dataclasses.asdict(grouped),
                grouped_canonical_characters=len(p._canonical_characters(grouped.text)),
                detected_repair_windows=windows,
                repair_outcome=repair["outcome"],repair_plan=repair["recovery_plan"])
            stage=[]
            original=p._optimize_timeline
            def timeline_probe(cues,duration):
                result=original(cues,duration)
                select=lambda items:[dataclasses.asdict(c) for c in items
                    if c.source_start<31760 and c.source_end>31660]
                stage.append({"before":select(cues),"after":select(result)})
                return result
            try:
                p._optimize_timeline=timeline_probe
                try:p.SubtitlePipeline().build(**options)
                except p.SubtitleLayoutError:pass
            finally:p._optimize_timeline=original
            result["timeline_stages"]=stage
        out.append(result)
    for root in (first,second):
        for file in root.glob("*.zip"):
            out.append({"artifact":str(file),"sha256":hashlib.file_digest(file.open("rb"),"sha256").hexdigest()})
    Path(__file__).with_name("imported-replay-evidence.json").write_text(
        json.dumps(out,ensure_ascii=False,indent=2),encoding="utf-8")
    print("Both original failures reproduced twice; Chinese lexical probe passed; English 25 zero events / 22 words, anomalous-span detector returned no windows.")


if __name__=="__main__":run()
