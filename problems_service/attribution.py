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


def initial_attribution(document, handle, contest_title, *, credit_author=None, authors="", reviewers=""):
    """A package cannot choose its contributor or refer to another stored attribution."""
    for key in ("attribution", "attribution_id", "contest_import"):
        document.pop(key, None)
    info = separate(document)
    if credit_author is False and not contest_title and not authors:
        raise HTTPException(422, "직접 제작한 문제가 아니면 대회 출처를 선택해 주세요.")
    if credit_author or (credit_author is None and not contest_title and not info["sources"]):
        info["credits"].append({"kind": "author", "name": "@" + handle})
    for kind, value in (("author", authors), ("reviewer", reviewers)):
        if value:
            names = value.split(",")
            if len(names) > 50 or any(not re.fullmatch(r"[a-z0-9_.]{3,24}", name) for name in names):
                raise HTTPException(422, "기여자 목록을 확인해 주세요.")
            info["credits"].extend({"kind": kind, "name": "@" + name} for name in names)
    return validate(info)


def preserve(document, previous):
    """Restore publication-owned fields, including sources still embedded in old notes."""
    document.pop("attribution", None)
    document.pop("contest_import", None)
    separate(document)
    document.pop("attribution")
    document.pop("attribution_id", None)
    if previous.get("attribution_id"):
        document["attribution_id"] = previous["attribution_id"]
    else:
        explicit = "attribution" in previous
        info = separate(previous)
        if explicit or info["sources"] or info["credits"]:
            document["attribution"] = info
    if "contest_import" in previous:
        document["contest_import"] = previous["contest_import"]


def contributors(info, reports):
    result = []
    seen = set()
    for credit in info.get("credits", []):
        name = credit["name"]
        key = credit["kind"], name.casefold()
        if key in seen:
            continue
        result.append({"kind": credit["kind"], **({"handle": name[1:]} if name.startswith("@") else {"name": name})})
        seen.add(key)
    for report in reports:
        key = report["kind"], "@" + report["handle"].casefold()
        if key not in seen:
            result.append(report)
            seen.add(key)
    return result
