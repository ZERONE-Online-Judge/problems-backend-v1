"""Separate source notices from notes without rewriting historical packages."""

import json
import re
from typing import Annotated, Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

META = re.compile(r"^\s*<!--ZOJ_META:(.*?)-->\s*", re.S)
# Imported contest links, bilingual archive notices, and HTML paragraphs.
# Only match a complete attribution at the very end, never a mention in prose.
SOURCE = re.compile(
    r"^[ \t]*(?P<p><p>)?(?:출처|source|出典|来源)[ \t]*[·:：][ \t]*"
    r"(?P<text>[^\r\n]+?)(?(p)</p>)[ \t]*$", re.I
)
Role = Literal["author", "reviewer", "translator", "ko_translation_edit", "editing", "correction", "data", "statement",
               "translation", "judge", "improvement"]
Language = Annotated[str, Field(pattern=r"^[A-Za-z][A-Za-z0-9-]{0,99}$")]


class Credit(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    kind: Role
    name: str = Field(min_length=1, max_length=120)

    @field_validator("name")
    @classmethod
    def valid_name(cls, name):
        if not name.isprintable() or (name.startswith("@") and not re.fullmatch(r"@[A-Za-z0-9_.-]{1,64}", name)):
            raise ValueError("Invalid contributor")
        return name


class Attribution(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # null follows the original catalog/contest name. An empty string hides it.
    label: str | None = Field(max_length=200)
    sources: dict[Language, Annotated[str, Field(max_length=32000)]] = Field(max_length=100)
    credits: list[Credit] = Field(max_length=200)

    @model_validator(mode="after")
    def normalize(self):
        if self.label is not None:
            self.label = " ".join(self.label.split())
        self.sources = {key: text.strip() for key, text in self.sources.items()}
        if len({(item.kind, item.name.casefold()) for item in self.credits}) != len(self.credits):
            raise ValueError("Duplicate contributor")
        return self


def validate(value):
    try:
        return Attribution.model_validate(value).model_dump()
    except ValidationError:
        raise HTTPException(422, "출처와 기여자의 역할, 이름, 중복 여부를 확인해 주세요.") from None


def split_note(note):
    body, _, last = note.rstrip().rpartition("\n")
    match = SOURCE.fullmatch(last)
    if not match or not match["text"].strip():
        return note, ""
    return body.rstrip(), match["text"].strip()


def separate_editorial_credit(info):
    # These two suffixes describe the same ZOJ adaptation in imported archives.
    # Match complete final fields only. Titles and license links stay intact.
    notices = {"한국어 번역 및 편집 ZOJ": "ko_translation_edit", "Formatting by ZOJ": "editing"}
    found = set()
    for language, source in info["sources"].items():
        text, _, suffix = source.rpartition(" · ")
        if text and suffix in notices:
            info["sources"][language] = text.rstrip()
            found.add(notices[suffix])
    if found:
        kind = "ko_translation_edit" if "ko_translation_edit" in found else "editing"
        credit = {"kind": kind, "name": "ZOJ"}
        if credit not in info["credits"]:
            info["credits"].append(credit)


def separate(document):
    """Normalize a freshly deserialized document for management and future edits."""
    info = document.setdefault("attribution", {"label": None, "sources": {}, "credits": []})
    for language, version in [(document.get("default_language") or "ko", document),
                              *(document.get("translations") or {}).items()]:
        statement = version.get("statement") or ""
        match = META.match(statement)
        if not match:
            continue
        try:
            metadata = json.loads(match[1])
        except ValueError:
            continue
        if not isinstance(metadata, dict) or not isinstance(metadata.get("note"), str):
            continue
        note, source = split_note(metadata["note"])
        if source:
            info["sources"].setdefault(language, source)
            metadata["note"] = note
            serialized = json.dumps(metadata, ensure_ascii=False, separators=(",", ":")).replace("-->", r"--\u003e")
            version["statement"] = statement[:match.start(1)] + serialized + statement[match.end(1):]
    separate_editorial_credit(info)
    return info


def contributors(info, reports):
    result = []
    seen = set()
    for credit in info.get("credits", []):
        name = credit["name"]
        result.append({"kind": credit["kind"], **({"handle": name[1:]} if name.startswith("@") else {"name": name})})
        seen.add((credit["kind"], name.casefold()))
    for report in reports:
        key = report["kind"], "@" + report["handle"].casefold()
        if key not in seen:
            result.append(report)
            seen.add(key)
    return result
