"""Supervised creation and sharing of image attachments in the private room."""

import base64

from .attachments import MAX_TURN_IMAGES, parse_image
from .image_generation import MAX_PROMPT_CHARS, load_generated_image
from .image_sources import fetch_web_image, read_workspace_image
from .page_fetch import MAX_URL
from .web_reader import known_web_url
from .x_browsing import get_x_photo


GENERATE_IMAGE_TOOL = {
    "name": "generate_image",
    "description": "Send a text prompt to OpenAI GPT Image 2.6 Sunburst to generate one image. "
                   "The receipt gives a private image_id usable on later turns. "
                   "Use share_image separately to display it to Mike and see its pixels.",
    "inputSchema": {"type": "object", "additionalProperties": False,
                    "properties": {"prompt": {"type": "string", "minLength": 1, "maxLength": MAX_PROMPT_CHARS}},
                    "required": ["prompt"]},
}

SHARE_IMAGE_TOOL = {
    "name": "share_image",
    "description": "Send one image to Mike’s private web room. It appears as your message with its pixels "
                   "also available to you. Select a source and supply only its matching fields. "
                   "For room images use the original event ID and optionally the attachment’s position. "
                   "Use history_open to inspect a room event’s attachment list.",
    "inputSchema": {"type": "object", "additionalProperties": False, "properties": {
        "source": {"type": "string", "enum": ["generated", "workspace", "room", "url", "x"]},
        "caption": {"type": "string", "maxLength": 2000, "description": "Optional message to show with the photo."},
        "image_id": {"type": "string", "description": "generated: ID from generate_image."},
        "path": {"type": "string", "description": "workspace: relative private workspace file, or absolute /work/ "
                                                 "coding path (includes approved imports and cloned repos)."},
        "event_id": {"type": "integer", "minimum": 1, "description": "room: event with the image, e.g. 42 for room:42."},
        "position": {"type": "integer", "minimum": 0, "maximum": MAX_TURN_IMAGES - 1,
                     "description": "room: zero-based position shown by history_open, default 0 (first image)."},
        "url": {"type": "string", "maxLength": MAX_URL,
                "description": "url: exact public HTTPS image URL supplied by Mike, search, or a displayed link."},
        "post": {"type": "string", "description": "x: public post ID or URL from an X read this turn."},
        "media_key": {"type": "string", "description": "x: key from that post’s photos list."},
    }, "required": ["source"]},
}


def share_image(arguments, *, state, store, thread, batch_id, call_id, workspace_root, socket_path, x_turn):
    if not isinstance(arguments, dict):
        return {"error": "Supply an image source and its matching fields."}
    fields = {"generated": {"image_id"}, "workspace": {"path"}, "room": {"event_id"},
              "url": {"url"}, "x": {"post", "media_key"}}
    source = arguments.get("source")
    if not isinstance(source, str) or source not in fields:
        return {"error": "Choose one image source: generated, workspace, room, url or x."}
    provided = set(arguments) - {"source", "caption"}
    if source == "room":
        provided.discard("position")
    if provided != fields[source]:
        return {"error": f"For source {source}, supply {', '.join(sorted(fields[source]))}"
                         + (" and optionally position." if source == "room" else ".")}
    caption = arguments.get("caption", "")
    if not isinstance(caption, str) or len(caption) > 2000:
        return {"error": "caption must be text of at most 2,000 characters."}
    try:
        if source == "generated":
            image = load_generated_image(state, thread, arguments["image_id"], socket_path=socket_path)
        elif source == "workspace":
            image = read_workspace_image(arguments["path"], workspace_root=workspace_root, socket_path=socket_path)
        elif source == "room":
            event_id, position = arguments["event_id"], arguments.get("position", 0)
            if type(event_id) is not int or not 1 <= event_id < 2**63:
                raise ValueError("event_id must be a positive room event number.")
            if type(position) is not int or not 0 <= position < MAX_TURN_IMAGES:
                raise ValueError(f"position must be between 0 and {MAX_TURN_IMAGES - 1}.")
            data = store.image_data(event_id, position)
            if data is None:
                raise ValueError("No attachment at that room event and position. Check the event with history_open.")
            image = parse_image({"mime_type": "image/png", "data": base64.b64encode(data).decode("ascii")})
        elif source == "url":
            url = arguments["url"]
            if not isinstance(url, str) or not url.startswith("https://") or len(url) > MAX_URL:
                raise ValueError("Supply an exact public HTTPS image URL.")
            if not ((x_turn and x_turn.has_link(url)) or known_web_url(store, thread, batch_id, url)):
                raise ValueError("Use an image URL from Mike, search, an expanded X link this turn or one "
                                 "displayed by read_web_page with include_links=true.")
            image = fetch_web_image(url, socket_path=socket_path)
        else:
            if x_turn is None:
                raise ValueError("X browsing is disabled in this room.")
            post, image = get_x_photo(arguments["post"], arguments["media_key"], x_turn)
            caption = (caption.rstrip() + "\n\n" if caption.strip() else "") + f"https://x.com/i/web/status/{post}"
        return store.share_image(thread, batch_id, call_id, caption, image)
    except ValueError as exc:
        return {"error": str(exc)}
