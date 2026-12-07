"""Story Mode: write and edit narration scripts, then generate the voiceover."""

import hmac

from fastapi import APIRouter, Request
from fastapi.concurrency import run_in_threadpool

from ..errors import ApiError
from ..models import Ok, PlaybackLink
from ..social.security import SocialUser
from ..story.models import (
    Story,
    StoryAssets,
    StoryCreateRequest,
    StoryGenres,
    StoryImageLinks,
    StoryLibrary,
    StoryLibraryImage,
    StoryList,
    StoryPresets,
    StoryRegenerateRequest,
    StoryRenderList,
    StoryRenderRequest,
    StoryRevision,
    StorySceneOrder,
    StorySceneUpdate,
    StoryScriptUpdate,
    StorySettingsUpdate,
    StoryVoiceRequest,
    StoryVoices,
    StoryVoiceSampleRequest,
)
from ..story.script import LENGTHS
from .media import media_signature, stream_file

router = APIRouter(prefix="/v1", tags=["Story"])


def service(request: Request):
    return request.app.state.story


@router.get("/story-genres", response_model=StoryGenres, operation_id="listStoryGenres")
def genres(request: Request, user: SocialUser):
    return {"genres": service(request).genres(), "lengths": list(LENGTHS)}


@router.post("/stories", response_model=Story, operation_id="createStory")
def create(body: StoryCreateRequest, request: Request, user: SocialUser):
    return service(request).create(user, body.model_dump())


@router.get("/stories", response_model=StoryList, operation_id="listStories")
def list_stories(request: Request, user: SocialUser):
    return {"stories": service(request).list(user)}


@router.get("/stories/{id}", response_model=Story, operation_id="getStory")
def get_story(id: str, request: Request, user: SocialUser):
    return service(request).get(user, id)


@router.put("/stories/{id}/script", response_model=Story, operation_id="updateStoryScript")
def update_script(id: str, body: StoryScriptUpdate, request: Request, user: SocialUser):
    return service(request).edit(user, id, body.revision, body.script.model_dump())


@router.post(
    "/stories/{id}/script/regenerate", response_model=Story, operation_id="regenerateStoryScript"
)
def regenerate(id: str, body: StoryRegenerateRequest, request: Request, user: SocialUser):
    return service(request).regenerate(user, id, body.revision, body.shorten)


@router.delete("/stories/{id}", response_model=Ok, operation_id="deleteStory")
def delete(id: str, request: Request, user: SocialUser):
    service(request).delete(user, id)
    return {"ok": True}


@router.get("/story-voices", response_model=StoryVoices, operation_id="listStoryVoices")
def voices(request: Request, user: SocialUser):
    return service(request).voices()


@router.post("/stories/{id}/voice", response_model=Story, operation_id="requestStoryVoice")
def request_voice(id: str, body: StoryVoiceRequest, request: Request, user: SocialUser):
    """Queue voice generation; poll GET /v1/stories/{id} until status is "voiced"."""
    return service(request).request_voice(user, id, body.model_dump())


@router.post(
    "/stories/{id}/voice/playback",
    response_model=PlaybackLink,
    operation_id="getStoryVoicePlayback",
)
def voice_playback(id: str, request: Request, user: SocialUser):
    return service(request).playback(user, id)


@router.get("/story-audio/{story_id}", operation_id="streamStoryAudio")
def stream_voice(story_id: str, request: Request, expires: int, signature: str):
    settings = request.app.state.settings
    expected = media_signature(f"story:{story_id}", expires, settings.media_signing_key)
    if expires <= int(request.app.state.clock()) or not hmac.compare_digest(signature, expected):
        raise ApiError("UNAUTHENTICATED", "This playback link is invalid or expired.", 401)
    return stream_file(request, service(request).voice_file(story_id), "audio/wav")


@router.get("/story-assets", response_model=StoryAssets, operation_id="listStoryAssets")
def assets(request: Request, user: SocialUser):
    """Backgrounds (bundled loops, your folder, your uploads), music and caption styles."""
    return service(request).assets(user)


@router.post("/stories/{id}/render", response_model=Story, operation_id="renderStory")
def render(id: str, body: StoryRenderRequest, request: Request, user: SocialUser):
    """Queue the final render; poll GET /v1/stories/{id} until status is "rendered"."""
    return service(request).request_render(user, id, body.model_dump())


@router.get(
    "/stories/{id}/renders", response_model=StoryRenderList, operation_id="listStoryRenders"
)
def renders(id: str, request: Request, user: SocialUser):
    return {"renders": service(request).renders(user, id)}


@router.post(
    "/stories/{id}/images/links", response_model=StoryImageLinks, operation_id="getStoryImageLinks"
)
def image_links(id: str, request: Request, user: SocialUser):
    """Signed links to the AI pictures of the last render (thumbnails in the editor)."""
    return {"scenes": service(request).image_links(user, id)}


@router.get("/story-images/{story_id}/{scene_id}", operation_id="streamStoryImage")
def stream_image(story_id: str, scene_id: int, request: Request, expires: int, signature: str):
    settings = request.app.state.settings
    message = f"story-image:{story_id}:{scene_id}"
    expected = media_signature(message, expires, settings.media_signing_key)
    if expires <= int(request.app.state.clock()) or not hmac.compare_digest(signature, expected):
        raise ApiError("UNAUTHENTICATED", "This picture link is invalid or expired.", 401)
    return stream_file(request, service(request).image_file(story_id, scene_id), "image/png")


# ---------- scene editor ----------


@router.get("/story-presets", response_model=StoryPresets, operation_id="listStoryPresets")
def presets(request: Request, user: SocialUser):
    """Voice and visual style presets (defined as JSON; see app/story/presets)."""
    return service(request).presets()


@router.patch("/stories/{id}/settings", response_model=Story, operation_id="updateStorySettings")
def update_settings(id: str, body: StorySettingsUpdate, request: Request, user: SocialUser):
    """Title, hook, the video's default voice and style, background, music and captions."""
    return service(request).update_settings(user, id, body.model_dump(exclude_unset=True))


@router.patch(
    "/stories/{id}/scenes/{scene_id}", response_model=Story, operation_id="updateStoryScene"
)
def update_scene(
    id: str, scene_id: int, body: StorySceneUpdate, request: Request, user: SocialUser
):
    """Edit one scene; only the fields sent change. Each edit can be undone."""
    return service(request).edit_scene(user, id, scene_id, body.model_dump(exclude_unset=True))


@router.post(
    "/stories/{id}/scenes/{scene_id}/duplicate",
    response_model=Story,
    operation_id="duplicateStoryScene",
)
def duplicate_scene(
    id: str, scene_id: int, body: StoryRevision, request: Request, user: SocialUser
):
    return service(request).duplicate_scene(user, id, scene_id, body.revision)


@router.delete(
    "/stories/{id}/scenes/{scene_id}", response_model=Story, operation_id="deleteStoryScene"
)
def delete_scene(id: str, scene_id: int, revision: int, request: Request, user: SocialUser):
    return service(request).delete_scene(user, id, scene_id, revision)


@router.put("/stories/{id}/scene-order", response_model=Story, operation_id="reorderStoryScenes")
def reorder_scenes(id: str, body: StorySceneOrder, request: Request, user: SocialUser):
    """Reorder scenes by id. Reordering never re-renders a scene."""
    return service(request).reorder_scenes(user, id, body.revision, body.order)


@router.post(
    "/stories/{id}/scenes/{scene_id}/undo", response_model=Story, operation_id="undoStoryScene"
)
def undo_scene(id: str, scene_id: int, body: StoryRevision, request: Request, user: SocialUser):
    """Put back the scene's previous version (text, image and settings)."""
    return service(request).undo_scene(user, id, scene_id, body.revision)


@router.post(
    "/stories/{id}/scenes/{scene_id}/regenerate",
    response_model=Story,
    operation_id="regenerateStoryScene",
)
def regenerate_scene(
    id: str, scene_id: int, body: StoryRevision, request: Request, user: SocialUser
):
    """A new take of this scene only (voice, AI picture, captions), queued for a preview."""
    return service(request).regenerate_scene(user, id, scene_id, body.revision)


@router.post(
    "/stories/{id}/scenes/{scene_id}/preview",
    response_model=Story,
    operation_id="previewStoryScene",
)
def preview_scene(id: str, scene_id: int, request: Request, user: SocialUser):
    """Queue a quick low-resolution preview of one scene; poll the story for its link."""
    return service(request).preview(user, id, scene_id)


@router.post("/stories/{id}/preview", response_model=Story, operation_id="previewStory")
def preview_story(id: str, request: Request, user: SocialUser):
    """Queue a quick low-resolution preview of the whole video."""
    return service(request).preview(user, id)


@router.post(
    "/stories/{id}/voice-sample", response_model=PlaybackLink, operation_id="sampleStoryVoice"
)
def voice_sample(id: str, body: StoryVoiceSampleRequest, request: Request, user: SocialUser):
    """Speak one sentence with a voice preset (the scene's first sentence if given)."""
    return service(request).voice_sample(user, id, body.model_dump())


@router.get("/stories/{id}/images", response_model=StoryLibrary, operation_id="listStoryImages")
def list_images(id: str, request: Request, user: SocialUser):
    """The story's image library: uploads with their licence, and its AI pictures."""
    return {"images": service(request).library(user, id)}


@router.post(
    "/stories/{id}/images", response_model=StoryLibraryImage, operation_id="uploadStoryImage"
)
async def upload_image(
    id: str,
    request: Request,
    user: SocialUser,
    licence: str,
    rightsConfirmed: bool = False,
    filename: str = "",
    credit: str = "",
    sourceUrl: str = "",
):
    """Upload a PNG, JPEG or WebP (the raw bytes as the body, up to 15 MB). You must own
    the image or have a licence for it; the licence and credit are kept with it."""
    from ..story.service import MAX_IMAGE_BYTES

    mime = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_IMAGE_BYTES:
        raise ApiError("IMAGE_TOO_LARGE", "Images can be up to 15 MB.", 413)
    data = bytearray()
    async for chunk in request.stream():
        data += chunk
        if len(data) > MAX_IMAGE_BYTES:
            raise ApiError("IMAGE_TOO_LARGE", "Images can be up to 15 MB.", 413)
    details = {
        "licence": licence,
        "rightsConfirmed": rightsConfirmed,
        "filename": filename,
        "credit": credit,
        "sourceUrl": sourceUrl,
    }
    return await run_in_threadpool(service(request).add_image, user, id, bytes(data), mime, details)


@router.get("/story-files/{story_id}/{kind}/{name}", operation_id="streamStoryFile")
def stream_story_file(
    story_id: str, kind: str, name: str, request: Request, expires: int, signature: str
):
    """Signed links to editor media: library images, AI pictures, previews, samples."""
    settings = request.app.state.settings
    message = f"story-file:{story_id}:{kind}:{name}"
    expected = media_signature(message, expires, settings.media_signing_key)
    if expires <= int(request.app.state.clock()) or not hmac.compare_digest(signature, expected):
        raise ApiError("UNAUTHENTICATED", "This link is invalid or expired.", 401)
    path, mime = service(request).signed_file(story_id, kind, name)
    return stream_file(request, path, mime)
