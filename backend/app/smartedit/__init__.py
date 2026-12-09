"""Smart Edit: automatic multi-shot edits described by a versioned edit decision list.

An edit never touches the video directly. It is a JSON EDL (app/smartedit/edl.py) that
says which stretches of the source to keep, how to frame them, which overlays to add,
how subtitles look and how the audio is treated. Drafts come from rules or an LLM, the
validator fixes or rejects them, and the renderer compiles the EDL into FFmpeg.
"""
