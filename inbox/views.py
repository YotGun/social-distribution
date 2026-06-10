import base64
import json
import logging
import uuid as uuid_mod
from urllib.parse import urlparse
import re
from uuid import UUID

from django.db.models import Q
from django.core.files.base import ContentFile
from django.db.models import Q
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from authors.models import Author
from entries.models import Entry, HostedImage
from entries.visibility import can_view_entry, get_visible_comments_queryset
from follows.models import FollowRelationship
from interactions.models import Comment, CommentLike, EntryLike
from entries.remote_ingest import handle_remote_entry_payload, upsert_remote_author
from authors.services import normalize_author_fqid
from entries.distribution import distribute_existing_entries_to_remote_follower

logger = logging.getLogger(__name__)


def _extract_author_uuid_from_fqid(fqid):
    """Extract the author UUID segment from an FQID like .../api/authors/{uuid}."""
    if not fqid:
        return None
    match = re.search(r'/authors/([^/]+)', str(fqid))
    if match:
        extracted = match.group(1).strip()
        return extracted if extracted else None
    return None

def _resolve_local_author_for_inbox(author_serial: str) -> Author:
    """Robustly resolve the local author by UUID or FQID fallback to prevent 404s."""
    serial_str = str(author_serial).strip("/")
    
    try:
        # 1. Direct UUID match (safest and most common)
        uid = UUID(serial_str)
        return Author.objects.get(uuid=uid, is_deleted=False, is_local=True)
    except (ValueError, TypeError, Author.DoesNotExist):
        pass
    
    try:
        # 2. String match in case UUID lookup failed but it's a string PK
        return Author.objects.get(uuid=serial_str, is_deleted=False, is_local=True)
    except (ValueError, TypeError, Author.DoesNotExist):
        pass
        
    try:
        # 3. Fallback: Catch cases where the URL router passed the full FQID or extra paths
        return Author.objects.get(fqid__contains=serial_str, is_deleted=False, is_local=True)
    except Author.DoesNotExist:
        raise Author.DoesNotExist()

def _find_existing_follow_for_remote(local_author, remote_author, direction="outgoing"):
    if not remote_author.fqid:
        return None

    target_fqid = normalize_author_fqid(remote_author.fqid)
    target_uuid = _extract_author_uuid_from_fqid(target_fqid)

    if direction == "outgoing":
        qs = (
            FollowRelationship.objects.filter(
                follower=local_author,
                followee__is_local=False,
            )
            .exclude(followee=remote_author)
            .select_related("followee")
        )
    else:
        qs = (
            FollowRelationship.objects.filter(
                followee=local_author,
                follower__is_local=False,
            )
            .exclude(follower=remote_author)
            .select_related("follower")
        )

    for cand in qs:
        other = cand.followee if direction == "outgoing" else cand.follower
        other_fqid = normalize_author_fqid(other.fqid or "")

        if other_fqid and other_fqid == target_fqid:
            return cand

        other_uuid = _extract_author_uuid_from_fqid(other_fqid)
        if target_uuid and other_uuid and target_uuid == other_uuid:
            return cand

    return None


def _consolidate_follow_author(rel, remote_author, direction="outgoing"):
    """
    Update rel to reference the canonical remote_author and clean up the old
    Author stub (transferring its entries to the canonical Author first).
    """
    field = "followee" if direction == "outgoing" else "follower"
    old_author = getattr(rel, field)
    if old_author.pk == remote_author.pk:
        return

    setattr(rel, f"{field}_id", remote_author.pk)
    rel.save(update_fields=[f"{field}_id", "updated_at"])

    Entry.objects.filter(author=old_author).update(author=remote_author)

    still_used = FollowRelationship.objects.filter(
        Q(follower=old_author) | Q(followee=old_author)
    ).exists()
    if not still_used:
        old_author.delete()


def _handle_follow_payload(local_author: Author, payload: dict):
    actor_data = payload.get("actor")
    object_data = payload.get("object")
    state = payload.get("state")
    # Older clients/tests may omit `state`; treat that as a follow request.
    if state is None:
        state = "requesting"

    if not isinstance(actor_data, dict):
        raise ValueError("Follow payload is missing valid 'actor' author object.")
    if not isinstance(object_data, dict):
        raise ValueError("Follow payload is missing valid 'object' author object.")

    if state == "requesting":
        object_id = object_data.get("id")
        if local_author.fqid and object_id and local_author.fqid != object_id:
            raise ValueError("Inbox payload object does not match target local author.")

        remote_actor = upsert_remote_author(actor_data)
        if remote_actor.pk == local_author.pk:
            raise ValueError("Author cannot follow themselves.")

        rel = FollowRelationship.objects.filter(
            follower=remote_actor,
            followee=local_author,
        ).first()

        if rel is None:
            rel = _find_existing_follow_for_remote(
                local_author, remote_actor, direction="incoming"
            )
            if rel is not None:
                _consolidate_follow_author(rel, remote_actor, direction="incoming")

        if rel is None:
            rel = FollowRelationship.objects.create(
                follower=remote_actor,
                followee=local_author,
                status=FollowRelationship.Status.PENDING,
            )
        elif rel.status == FollowRelationship.Status.DENIED:
            rel.status = FollowRelationship.Status.PENDING
            rel.save(update_fields=["status", "updated_at"])

        # If the local author already follows the remote actor, treat this follow
        # as mutually approved (friendship bootstrap).
        outgoing_rel = FollowRelationship.objects.filter(
            follower=local_author,
            followee=remote_actor,
        ).first()
        if (
            rel.status != FollowRelationship.Status.APPROVED
            and outgoing_rel is not None
            and outgoing_rel.status != FollowRelationship.Status.DENIED
        ):
            rel.status = FollowRelationship.Status.APPROVED
            rel.save(update_fields=["status", "updated_at"])

            if outgoing_rel.status != FollowRelationship.Status.APPROVED:
                outgoing_rel.status = FollowRelationship.Status.APPROVED
                outgoing_rel.save(update_fields=["status", "updated_at"])

            # Follow was effectively accepted: push existing entries to the new follower.
            try:
                distribute_existing_entries_to_remote_follower(
                    entry_author=local_author,
                    remote_follower=remote_actor,
                )
            except Exception:
                # Inbox processing should not fail a follow request just because
                # entry fan-out failed.
                pass

    elif state in ("accepted", "rejected"):
        object_id = object_data.get("id")

        if local_author.fqid and object_id:
            if normalize_author_fqid(local_author.fqid) != normalize_author_fqid(object_id):
                raise ValueError("Inbox payload object does not match target local author.")

        remote_followee = upsert_remote_author(actor_data)
        if remote_followee.pk == local_author.pk:
            raise ValueError("Author cannot follow themselves.")

        new_status = (
            # From the sender (requester's) perspective, acceptance/rejection doesn't
            # matter: keep it as approved so the requester can assume the follow is
            # already accepted.
            FollowRelationship.Status.APPROVED
        )

        rel = FollowRelationship.objects.filter(
            follower=local_author,
            followee=remote_followee,
        ).first()

        if rel is None:
            rel = _find_existing_follow_for_remote(
                local_author, remote_followee, direction="outgoing"
            )
            if rel is not None:
                _consolidate_follow_author(rel, remote_followee, direction="outgoing")

        if rel is None:
            raise ValueError(
                "No existing outgoing follow request matches this follow state update."
            )

        changed = False
        if rel.followee_id != remote_followee.pk:
            rel.followee = remote_followee
            changed = True
        if rel.status != new_status:
            rel.status = new_status
            changed = True
        if changed:
            rel.save(update_fields=["followee", "status", "updated_at"])

    elif state == "withdrawn":
        remote_unfollower = upsert_remote_author(actor_data)
        FollowRelationship.objects.filter(
            follower=remote_unfollower,
            followee=local_author,
        ).delete()
        rel = FollowRelationship(
            follower=remote_unfollower,
            followee=local_author,
            status=FollowRelationship.Status.DENIED,
        )

    else:
        raise ValueError(f"Unsupported follow state: {state}")

    return rel


_BASE64_IMAGE_CONTENT_TYPES = {
    # Image entries are sent as base64 in `content`.
    # We accept multiple historical markers but normalize to the current
    # project-wide representation at ingest time.
    "Image",
    "application/base64",
    "image/png;base64",
    "image/jpeg;base64",
    "image/gif;base64",
    "image/webp;base64",
}

_CONTENT_TYPE_TO_EXT = {
    "Image": ".png",  # best-effort fallback (actual format guessed during ingest)
    "application/base64": ".png",  # best-effort fallback
    "image/png;base64": ".png",
    "image/jpeg;base64": ".jpg",
    "image/gif;base64": ".gif",
    "image/webp;base64": ".webp",
}


def _decode_and_store_image(entry: Entry, remote_author: Author, content: str, content_type: str) -> None:
    """
    Decode base64 image content from a remote entry payload and store it
    as a HostedImage linked to the entry, so the image is available locally.
    """
    try:
        image_data = base64.b64decode(content)
    except Exception:
        logger.warning("Failed to decode base64 image content for entry %s", entry.fqid)
        return

    ext = _CONTENT_TYPE_TO_EXT.get(content_type, ".png")
    filename = f"remote_{uuid_mod.uuid4().hex}{ext}"

    # Remove any previous hosted images for this entry (re-send / edit case)
    entry.hosted_images.all().delete()

    HostedImage.objects.create(
        uploaded_by=remote_author,
        file=ContentFile(image_data, name=filename),
        visibility=entry.visibility,
        entry=entry,
    )

    """
    Ingest a remote entry into the local database.
    The entry is associated with the remote author from the payload
    (not the local_author who owns the inbox — the local_author is the
    intended recipient/follower).

    If the entry carries base64-encoded image content (e.g. contentType
    "image/png;base64"), the image is decoded and stored as a local
    HostedImage so it is visible without fetching from the remote node.
    """
    author_data = payload.get("author")
    if not isinstance(author_data, dict):
        raise ValueError("Entry payload is missing valid 'author' object.")

    remote_author = upsert_remote_author(author_data)

    entry_fqid = payload.get("id")
    if not entry_fqid:
        raise ValueError("Entry payload is missing 'id' (FQID).")

    title = payload.get("title", "")
    description = payload.get("description", "")
    content = payload.get("content", "")
    content_type = payload.get("contentType", Entry.CONTENT_TEXT_PLAIN)
    visibility = payload.get("visibility", Entry.VISIBILITY_PUBLIC)
    web = payload.get("web", "")

    if not content:
        raise ValueError("Entry payload is missing 'content'.")

    # Detect base64 image payloads — store the image locally as a HostedImage.
    is_base64_image = content_type in _BASE64_IMAGE_CONTENT_TYPES
    stored_content_type = Entry.CONTENT_TEXT_PLAIN if is_base64_image else content_type

    try:
        entry = Entry.objects.get(fqid=entry_fqid)
        entry.title = title
        entry.description = description
        entry.content = content if not is_base64_image else ""
        entry.content_type = stored_content_type
        entry.visibility = visibility
        if web:
            entry.web = web
        entry.save()
        created = False
    except Entry.DoesNotExist:
        entry = Entry.objects.create(
            author=remote_author,
            title=title,
            description=description,
            content=content if not is_base64_image else "",
            content_type=stored_content_type,
            visibility=visibility,
            fqid=entry_fqid,
            web=web,
        )
        created = True

    if is_base64_image:
        _decode_and_store_image(entry, remote_author, content, content_type)

    return entry, created


def _handle_like_payload(local_author: Author, payload: dict):
    """
    Ingest a like from a remote author.
    The 'object' field determines whether this is an entry-like or comment-like
    by inspecting the FQID pattern.
    """
    author_data = payload.get("author")
    if not isinstance(author_data, dict):
        raise ValueError("Like payload is missing valid 'author' object.")

    remote_author = upsert_remote_author(author_data)

    object_fqid = payload.get("object")
    if not object_fqid:
        raise ValueError("Like payload is missing 'object' (target FQID).")

    # Normalize trailing slash for FQID matching
    fqid_stripped = object_fqid.rstrip("/")

    # Try exact FQID resolution first for robust interop.
    comment = (
        Comment.objects.filter(fqid=fqid_stripped).select_related("entry").first()
        or Comment.objects.filter(fqid=fqid_stripped + "/").select_related("entry").first()
        or Comment.objects.filter(fqid=object_fqid).select_related("entry").first()
    )
    if comment is not None:
        if not get_visible_comments_queryset(comment.entry, remote_author, is_admin=False).filter(
            pk=comment.pk
        ).exists():
            raise ValueError("Remote actor does not have access to this comment.")
        like, created = CommentLike.objects.get_or_create(
            author=remote_author,
            comment=comment,
        )
        return {"target_type": "comment", "like": like, "created": created}

    entry = (
        Entry.objects.filter(fqid=fqid_stripped).first()
        or Entry.objects.filter(fqid=fqid_stripped + "/").first()
        or Entry.objects.filter(fqid=object_fqid).first()
    )
    if entry is not None:
        if not can_view_entry(entry, remote_author, is_admin=False):
            raise ValueError("Remote actor does not have access to this entry.")
        like, created = EntryLike.objects.get_or_create(
            author=remote_author,
            entry=entry,
        )
        return {"target_type": "entry", "like": like, "created": created}

    raise ValueError(f"Like target '{object_fqid}' not found on this node.")


def _handle_like_delete_payload(local_author: Author, payload: dict):
    author_data = payload.get("author")
    if not isinstance(author_data, dict):
        raise ValueError("Like-delete payload is missing valid 'author' object.")

    remote_author = upsert_remote_author(author_data)
    object_fqid = payload.get("object")
    if not object_fqid:
        raise ValueError("Like-delete payload is missing 'object' (target FQID).")

    comment = Comment.objects.filter(fqid=object_fqid).select_related("entry").first()
    if comment is not None:
        deleted, _ = CommentLike.objects.filter(author=remote_author, comment=comment).delete()
        return {"target_type": "comment", "deleted": bool(deleted)}

    entry = Entry.objects.filter(fqid=object_fqid).first()
    if entry is not None:
        deleted, _ = EntryLike.objects.filter(author=remote_author, entry=entry).delete()
        return {"target_type": "entry", "deleted": bool(deleted)}

    raise ValueError(f"Like-delete target '{object_fqid}' not found on this node.")


def _handle_comment_payload(local_author: Author, payload: dict):
    author_data = payload.get("author")
    if not isinstance(author_data, dict):
        raise ValueError("Comment payload is missing valid 'author' object.")

    remote_author = upsert_remote_author(author_data)

    # Accept several alternate keys for the entry FQID. Different node teams
    # have used `entry`, `entry_id`, `post`, `post_id`, or `object` to point
    # at the target entry.
    entry_fqid = (
        payload.get("entry")
        or payload.get("entry_id")
        or payload.get("post")
        or payload.get("post_id")
        or payload.get("object")
    )

    # Some nodes nest the entry as an object instead of a bare string.
    if isinstance(entry_fqid, dict):
        entry_fqid = entry_fqid.get("id") or entry_fqid.get("fqid") or ""

    if not isinstance(entry_fqid, str) or not entry_fqid:
        raise ValueError("Comment payload is missing 'entry' (entry FQID).")

    # Normalize: try both with and without trailing slash for compatibility
    entry_fqid_stripped = entry_fqid.rstrip("/")
    entry = (
        Entry.objects.filter(fqid=entry_fqid_stripped).first()
        or Entry.objects.filter(fqid=entry_fqid_stripped + "/").first()
        or Entry.objects.filter(fqid=entry_fqid).first()
    )

    if entry is None:
        # Fallback: extract entry UUID from the FQID path and look up by UUID.
        # This handles cases where the remote node sends a slightly different
        # base URL (e.g. canonical vs proxy host) but still references our entry.
        match = re.search(r"/entries/([0-9a-fA-F-]{8,})", entry_fqid)
        if match:
            entry_uuid_str = match.group(1).strip("/")
            try:
                entry_uuid = UUID(entry_uuid_str)
                entry = Entry.objects.filter(uuid=entry_uuid).first()
            except (ValueError, TypeError):
                pass

    if entry is None:
        raise ValueError(f"Comment target entry '{entry_fqid}' not found on this node.")
    if not can_view_entry(entry, remote_author, is_admin=False):
        raise ValueError("Remote actor does not have access to this entry.")

    # Accept alternate keys for the comment text and coerce non-string values.
    comment_text = payload.get("comment")
    if comment_text is None:
        comment_text = payload.get("content")
    if comment_text is None:
        comment_text = payload.get("text")
    if comment_text is None:
        comment_text = payload.get("body")
    if comment_text is not None and not isinstance(comment_text, str):
        comment_text = str(comment_text)
    if not comment_text or not comment_text.strip():
        raise ValueError("Comment payload is missing non-empty 'comment'.")

    # Lenient contentType normalization: strip MIME params, lowercase, then
    # collapse to one of the two values our Comment model accepts.
    raw_content_type = payload.get("contentType") or payload.get("content_type") or Comment.CONTENT_TEXT_PLAIN
    if not isinstance(raw_content_type, str):
        raw_content_type = str(raw_content_type)
    normalized_ct = raw_content_type.split(";", 1)[0].strip().lower()
    if normalized_ct in ("text/markdown", "markdown", "text/commonmark", "commonmark", "md"):
        content_type = Comment.CONTENT_TEXT_MARKDOWN
    else:
        # Anything else (text/plain, plain, empty, unknown) → plain text.
        content_type = Comment.CONTENT_TEXT_PLAIN

    comment_fqid = payload.get("id")
    # Defensively truncate to fit our 500-char URLField if a remote node
    # sends an unusually long FQID.
    if isinstance(comment_fqid, str) and len(comment_fqid) > 500:
        comment_fqid = comment_fqid[:500]

    if isinstance(comment_fqid, str) and comment_fqid:
        comment, created = Comment.objects.get_or_create(
            fqid=comment_fqid,
            defaults={
                "author": remote_author,
                "entry": entry,
                "comment": comment_text,
                "content_type": content_type,
            },
        )
        if not created:
            changed = False
            if comment.comment != comment_text:
                comment.comment = comment_text
                changed = True
            if comment.content_type != content_type:
                comment.content_type = content_type
                changed = True
            if changed:
                comment.save(update_fields=["comment", "content_type"])
        return {"comment": comment, "created": created}

    # Best-effort fallback if an incoming node does not provide comment FQID.
    comment, created = Comment.objects.get_or_create(
        author=remote_author,
        entry=entry,
        comment=comment_text,
        content_type=content_type,
    )
    return {"comment": comment, "created": created}


def _handle_comment_delete_payload(local_author: Author, payload: dict):
    comment_fqid = payload.get("id")
    if not isinstance(comment_fqid, str) or not comment_fqid:
        raise ValueError("Comment-delete payload is missing 'id' (comment FQID).")

    comment = Comment.objects.filter(fqid=comment_fqid).first()
    if comment is None:
        return {"deleted": False}
    comment.delete()
    return {"deleted": True}


@csrf_exempt
@require_http_methods(["POST"])
def author_inbox(request, author_serial):
    """
    Remote inbox endpoint.

    Handles remote follow requests, entry/comment distribution, and like distribution.
    """

    if getattr(request, "_node_auth_disabled", False):
        return JsonResponse(
            {"type": "error", "detail": "This remote node is disabled."},
            status=403,
        )

    if getattr(request, "_node_auth_attempted", False) and not request.user.is_authenticated:
        return JsonResponse(
            {"type": "error", "detail": "Invalid remote node credentials."},
            status=401,
        )

    if not request.user.is_authenticated:
        return JsonResponse(
            {"type": "error", "detail": "Authentication required."},
            status=401,
        )

    if not hasattr(request.user, "remote_node"):
        return JsonResponse(
            {"type": "error", "detail": "Only authenticated remote nodes may POST to inbox."},
            status=403,
        )

    try:
        local_author = _resolve_local_author_for_inbox(author_serial)
    except Author.DoesNotExist:
        return JsonResponse(
            {"type": "error", "detail": "Target local author not found."},
            status=404,
        )

    try:
        payload = json.loads(request.body.decode("utf-8"))
    except json.JSONDecodeError:
        return JsonResponse(
            {"type": "error", "detail": "Invalid JSON body."},
            status=400,
        )

    payload_type = (payload.get("type") or "").lower()

    if payload_type == "follow":
        try:
            rel = _handle_follow_payload(local_author, payload)
        except ValueError as exc:
            return JsonResponse(
                {"type": "error", "detail": str(exc)},
                status=400,
            )
        except Exception as exc:
            logger.exception("Unexpected error while handling follow payload")
            return JsonResponse(
                {"type": "error", "detail": str(exc)},
                status=500,
            )

        return JsonResponse(
            {
                "type": "success",
                "detail": "Follow request received.",
                "state": rel.state,
                "follower": rel.follower.fqid,
                "followee": rel.followee.fqid,
            },
            status=201,
        )

    if payload_type == "entry":
        try:
            if not _remote_entry_allowed_for_recipient(local_author, payload):
                return JsonResponse(
                    {
                        "type": "error",
                        "detail": "Remote entry is not allowed for this inbox recipient.",
                    },
                    status=403,
                )

            logger.warning(
                "INBOX ENTRY RECEIVED: local_author=%s payload_id=%s payload_visibility=%s payload_type=%s payload_author=%s",
                local_author.fqid or local_author.uuid,
                payload.get("id"),
                payload.get("visibility"),
                payload.get("type"),
                (payload.get("author") or {}).get("id"),
            )

            entry, created = handle_remote_entry_payload(payload)

            logger.warning(
                "INBOX ENTRY INGESTED: local_author=%s entry_fqid=%s created=%s visibility=%s is_deleted=%s deleted_at=%s",
                local_author.fqid or local_author.uuid,
                entry.fqid,
                created,
                entry.visibility,
                entry.is_deleted,
                entry.deleted_at,
            )
        except ValueError as exc:
            return JsonResponse(
                {"type": "error", "detail": str(exc)},
                status=400,
            )

        return JsonResponse(
            {
                "type": "success",
                "detail": "Entry received." if created else "Entry updated.",
                "entry_id": entry.fqid,
            },
            status=201 if created else 200,
        )

    if payload_type == "entries":
        try:
            src = payload.get("src") or []
            if not isinstance(src, list):
                raise ValueError("Entries batch payload missing valid 'src' list.")

            created_count = 0
            updated_count = 0

            for entry_payload in src:
                if not isinstance(entry_payload, dict):
                    raise ValueError("Entries batch contains a non-object item in 'src'.")

                if not _remote_entry_allowed_for_recipient(local_author, entry_payload):
                    return JsonResponse(
                        {"type": "error", "detail": "Remote entry is not allowed for this inbox recipient."},
                        status=403,
                    )

                entry, created = handle_remote_entry_payload(entry_payload)
                if created:
                    created_count += 1
                else:
                    updated_count += 1

        except ValueError as exc:
            return JsonResponse({"type": "error", "detail": str(exc)}, status=400)
        except Exception as exc:
            logger.exception("Unexpected error while handling entries batch")
            return JsonResponse({"type": "error", "detail": str(exc)}, status=500)

        return JsonResponse(
            {
                "type": "success",
                "detail": "Entries batch received.",
                "created": created_count,
                "updated": updated_count,
            },
            status=201,
        )

    if payload_type == "like":
        try:
            result = _handle_like_payload(local_author, payload)
        except ValueError as exc:
            return JsonResponse(
                {"type": "error", "detail": str(exc)},
                status=400,
            )
        except Exception as exc:
            logger.exception("Unexpected error while handling like payload: %s", payload)
            return JsonResponse(
                {"type": "error", "detail": str(exc)},
                status=500,
            )

        return JsonResponse(
            {
                "type": "success",
                "detail": f"{result['target_type'].title()} like received.",
                "created": result["created"],
            },
            status=201 if result["created"] else 200,
        )

    if payload_type == "like_delete":
        try:
            result = _handle_like_delete_payload(local_author, payload)
        except ValueError as exc:
            return JsonResponse(
                {"type": "error", "detail": str(exc)},
                status=400,
            )
        except Exception as exc:
            logger.exception("Unexpected error while handling like_delete payload: %s", payload)
            return JsonResponse(
                {"type": "error", "detail": str(exc)},
                status=500,
            )
        return JsonResponse(
            {
                "type": "success",
                "detail": f"{result['target_type'].title()} like removed.",
                "deleted": result["deleted"],
            },
            status=200,
        )

    if payload_type == "comment":
        try:
            result = _handle_comment_payload(local_author, payload)
        except ValueError as exc:
            logger.warning(
                "Comment payload rejected (ValueError): %s — payload=%s",
                exc,
                payload,
            )
            return JsonResponse(
                {"type": "error", "detail": str(exc)},
                status=400,
            )
        except Exception as exc:
            logger.exception("Unexpected error while handling comment payload: %s", payload)
            return JsonResponse(
                {"type": "error", "detail": str(exc)},
                status=500,
            )
        return JsonResponse(
            {
                "type": "success",
                "detail": "Comment received." if result["created"] else "Comment updated.",
                "created": result["created"],
                "comment_id": result["comment"].fqid,
            },
            status=201 if result["created"] else 200,
        )

    if payload_type == "comment_delete":
        try:
            result = _handle_comment_delete_payload(local_author, payload)
        except ValueError as exc:
            return JsonResponse(
                {"type": "error", "detail": str(exc)},
                status=400,
            )
        except Exception as exc:
            logger.exception("Unexpected error while handling comment_delete payload: %s", payload)
            return JsonResponse(
                {"type": "error", "detail": str(exc)},
                status=500,
            )
        return JsonResponse(
            {
                "type": "success",
                "detail": "Comment removed." if result["deleted"] else "Comment already absent.",
                "deleted": result["deleted"],
            },
            status=200,
        )

    return JsonResponse(
        {"type": "error", "detail": f"Unsupported inbox payload type: {payload_type}"},
        status=400,
    )

def _remote_entry_allowed_for_recipient(local_author: Author, payload: dict) -> bool:
    """
    Decide whether a remote entry payload is allowed to be delivered into
    local_author's inbox.

    Rule (simplified):
    - Accept all entry visibilities from remote nodes (PUBLIC/UNLISTED/FRIENDS/DELETED).
    - Enforce visibility when *displaying* content (stream/detail endpoints), not at inbox ingress.
    """
    author_data = payload.get("author")
    if not isinstance(author_data, dict):
        raise ValueError("Entry payload is missing valid 'author' object.")

    # Still upsert the remote author for consistent DB state even if the entry is hidden later.
    upsert_remote_author(author_data)
    return True