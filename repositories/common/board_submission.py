"""Decode a board form before starting any database or filesystem writes."""

from dataclasses import dataclass
import json


class InvalidSubmission(ValueError):
    pass


def _decode(value, kind, field):
    try:
        parsed = value if isinstance(value, kind) else json.loads(value)
    except (ValueError, TypeError) as exc:
        raise InvalidSubmission(f"{field} 데이터 형식을 확인해주세요.") from exc
    if not isinstance(parsed, kind):
        raise InvalidSubmission(f"{field} 데이터 형식을 확인해주세요.")
    return parsed


# Older forms post one JSON object per section, alongside plain identifier,
# author and editor fields. Never try to decode the latter as section data.
_PLAIN = {"created_by", "updated_by", "actor_label", "user_id", "user_name", "login_id",
          "emp_id", "userid", "detailed_content", "detail_content", "detailedContent", "content",
          "custom_data", "attachment_data", "deleted_attachments", "sections"}


@dataclass
class BoardSubmission:
    fields: dict
    attachments: list
    deleted: list

    @classmethod
    def parse(cls, form, identifier):
        fields = {}
        if "sections" in form:
            fields.update(_decode(form["sections"], dict, "sections"))
        else:
            for key, value in form.items():
                if key == identifier or key in _PLAIN:
                    continue
                if (isinstance(value, dict) or key == "additional" or key.endswith("_info") or
                        isinstance(value, str) and value.lstrip().startswith("{")):
                    fields.update(_decode(value, dict, key))
        if "custom_data" in form:
            fields.update(_decode(form["custom_data"], dict, "custom_data"))
        attachments = _decode(form.get("attachment_data", []), list, "attachment_data")
        deleted = _decode(form.get("deleted_attachments", []), list, "deleted_attachments")
        if any(not isinstance(m, dict) for m in attachments):
            raise InvalidSubmission("첨부파일 정보를 확인해주세요.")
        ids = [m["id"] for m in attachments if m.get("id") and not m.get("isNew")]
        if any(not str(i).strip().isdecimal() for i in [*deleted, *ids]):
            raise InvalidSubmission("첨부파일 번호를 확인해주세요.")
        return cls(fields, attachments, [int(i) for i in deleted])

    def save_attachments(self, conn, db_path, board, identifier, files, actor, *, editing=False):
        """Keep all writes in the same transaction as the parent and detail."""
        if not files and not (editing and (self.deleted or self.attachments)):
            return
        from board_services import AttachmentService

        service = AttachmentService(board, db_path, conn)
        if editing and self.deleted:
            service.delete(self.deleted, item_id=identifier)
        pending = []
        for meta in self.attachments:
            if editing and meta.get("id") and not meta.get("isNew"):
                if "description" in meta and int(meta["id"]) not in self.deleted:
                    service.update_meta(int(meta["id"]), {"description": meta["description"]},
                                        item_id=identifier)
            else:
                pending.append(meta)
        for i, info in enumerate(files):
            meta = {"uploaded_by": actor or "system"}
            if i < len(pending):
                meta["description"] = pending[i].get("description", "")
            service.add(identifier, info["file"], meta)
