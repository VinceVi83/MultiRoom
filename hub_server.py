"""MultiRoom Hub Server — central HTTP gateway of A.L.I.S.U.

FastAPI app served by uvicorn on 0.0.0.0:cfg.sys.HUB_PORT. It receives user
commands, routes them to RouterLLM (plugin/service dispatcher) and drives local
PulseAudio sinks through pactl: volume control, voice announcements (TTS -> WAV
-> mpv) and per-user sessions (UserSession).

Endpoints:
    POST   /command              Queue a command for LLM routing. Rejects unknown users
                                 (403), transcribes commands containing "http" (STT) first,
                                 blocks until the reply arrives (180 s, else 504).
    DELETE /session/{username}   Remove a session and stop all its services (404 if none).
    POST   /play_announcement    Synthesize `text` into a WAV file (lang: jp, en or fren)
                                 and announce it, then return the generated file path.
    POST   /announcement         Play an audio file on `location` (default sink otherwise):
                                 toggles active "Music VLC" sessions, unmutes and boosts the
                                 sink, plays with mpv, restores volume and VLC in `finally`.
    GET    /getVolume            Read the volume of the default sink; with `location`,
                                 delegates to the remote device API (501 for now).
    POST   /setVolume            Set the sink volume (0-100); with `location`, sets the
                                 remote device volume (501 for now). Records history.
    GET    /getAllVolumes        Merge live volumes of every PulseAudio sink, cached
                                 per-device [current, previous] values and remote volumes.

Internals: pactl wrappers (_pulse_env, _run_pactl_command, _list_sinks,
_read_sink_volume, _resolve_sink_name), lazy sink detection (_detect_audio_sink,
_get_audio_sink), volume history (_record_device_volume, _device_volumes), TTS
(_create_vocal, _create_vocal_jp, _transcribe_with_llm) and the remote-volume
stubs (_fetch_remote_device_volumes, _get_remote_volume, _set_remote_volume).

Notes: CLI flags -d/--debug, -v/--verbose, -r/--report and --no-bypass configure
`cfg`. Remote volume calls are placeholders pending the companion HTTP service.
"""
import os
import re
import subprocess
import sys
import threading
import time
import requests
from concurrent.futures import Future
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel
from common.conf_manager import cfg
from tools.task_context import TaskContext
from router_llm import RouterLLM
from user_session import UserSession
from common.llm_client import llm

import logging
logger = logging.getLogger(__name__)

cfg.debug = 1 if "-d" in sys.argv or "--debug" in sys.argv else 0
cfg.verbose = 1 if "-v" in sys.argv or "--verbose" in sys.argv else 0
cfg.report = 1 if "-r" in sys.argv or "--report" in sys.argv else 0
cfg.no_bypass = 0 if "--no-bypass" in sys.argv else 1

app = FastAPI(
    title="A.L.I.S.U Hub Server",
    description=(
        "Central HTTP gateway of the A.L.I.S.U. multiroom orchestrator. Routes "
        "natural-language commands to the LLM dispatcher, manages per-user "
        "sessions, and drives local PulseAudio sinks through pactl (volume "
        "control and TTS voice announcements)."
    ),
    version="1.0.0"
)

router = RouterLLM()

sessions: dict[str, UserSession] = {}
sessions_lock = threading.Lock()

_audio_sink = None
_audio_sink_lock = threading.Lock()

_device_volumes: dict[str, list[int | None]] = {}
_device_volumes_lock = threading.Lock()


def _pulse_env() -> dict:
    env = os.environ.copy()
    env['XDG_RUNTIME_DIR'] = '/run/user/1000'
    env['PULSE_SERVER'] = 'unix:/run/user/1000/pulse/native'
    return env


def _run_pactl_command(args, check=True):
    try:
        result = subprocess.run(
            ["pactl"] + args,
            capture_output=True,
            text=True,
            check=check,
            env=_pulse_env(),
        )
        return result
    except subprocess.CalledProcessError as e:
        if check:
            raise
        return e


def _detect_audio_sink():
    try:
        _run_pactl_command(["get-sink-volume", "@DEFAULT_SINK@"])
        return "@DEFAULT_SINK@"
    except subprocess.CalledProcessError:
        pass

    try:
        result = _run_pactl_command(["list", "short", "sinks"])
        lines = result.stdout.strip().split('\n')
        if lines and lines[0]:
            first_sink_index = lines[0].split('\t')[0]
            logger.info(f"Using first available audio sink: {first_sink_index}")
            return first_sink_index

        logger.error("No audio sinks found")
        return None
    except Exception as e:
        logger.error(f"Failed to detect audio sink: {e}")
        return None


def _get_audio_sink():
    global _audio_sink
    with _audio_sink_lock:
        if _audio_sink is None:
            _audio_sink = _detect_audio_sink()
        return _audio_sink


def _list_sinks() -> list[tuple[str, str]]:
    result = _run_pactl_command(["list", "short", "sinks"])
    sinks = []
    for line in result.stdout.strip().split('\n'):
        if not line:
            continue
        parts = line.split('\t')
        if len(parts) >= 2:
            sinks.append((parts[0], parts[1]))
    return sinks


def _read_sink_volume(sink: str) -> int | None:
    try:
        result = _run_pactl_command(["get-sink-volume", sink])
    except subprocess.CalledProcessError as e:
        logger.error(f"get-sink-volume failed for {sink}: {e.stderr}")
        return None
    m = re.search(r'(\d+)%', result.stdout)
    return int(m.group(1)) if m else None


def _resolve_sink_name(sink: str) -> str:
    if sink == "@DEFAULT_SINK@":
        try:
            name = _run_pactl_command(["get-default-sink"]).stdout.strip()
            if name:
                return name
        except subprocess.CalledProcessError:
            pass
        return sink
    try:
        for index, name in _list_sinks():
            if index == sink or name == sink:
                return name
    except subprocess.CalledProcessError:
        pass
    return sink


def _record_device_volume(sink: str, volume: int):
    with _device_volumes_lock:
        entry = _device_volumes.get(sink)
        if entry is None:
            _device_volumes[sink] = [volume, None]
        else:
            entry[1] = entry[0]
            entry[0] = volume


# PLACEHOLDER — Fetch remote device volumes (off-PC) through the HTTP endpoint
# managed by the other project. Expected remote contract:
# {device_name: [current_value, last_value]}.
# TODO: implement the real call, for example:
#     r = requests.get(
#         f"http://{cfg.common.multiroom.host}:{cfg.common.multiroom.port}/getAllVolumes",
#         timeout=5,
#     )
#     r.raise_for_status()
#     return r.json()["volumes"]
def _fetch_remote_device_volumes() -> dict[str, list[int | None]]:
    return {}


# PLACEHOLDER — Read the volume of a remote device through the HTTP endpoint
# managed by the other project (to be implemented later). pactl
# (`get-sink-volume`) only works on the local PC sink: empty location ->
# default sink, otherwise -> remote device.
# TODO: implement the real call, for example:
#     r = requests.get(
#         f"http://{cfg.common.multiroom.host}:{cfg.common.multiroom.port}/getVolume",
#         params={"location": location},
#         timeout=5,
#     )
#     r.raise_for_status()
#     return r.json()["volume"]
def _get_remote_volume(location: str) -> int:
    raise HTTPException(
        status_code=501,
        detail=f"Remote volume read not implemented yet (location: {location})",
    )


# PLACEHOLDER — Set the volume of a remote device through the HTTP endpoint
# managed by the other project (to be implemented later).
# TODO: implement the real call, for example:
#     r = requests.post(
#         f"http://{cfg.common.multiroom.host}:{cfg.common.multiroom.port}/setVolume",
#         json={"volume": volume, "location": location},
#         timeout=5,
#     )
#     r.raise_for_status()
#     return r.json()["volume"]
def _set_remote_volume(location: str, volume: int) -> int:
    raise HTTPException(
        status_code=501,
        detail=f"Remote volume set not implemented yet (location: {location})",
    )


class CommandRequest(BaseModel):
    username: str
    command: str
    origin: str | None = None
    reporting: bool = True

class AnnouncementRequest(BaseModel):
    file_path: str
    location: str | None = None

class AnnouncementTTSRequest(BaseModel):
    text: str
    lang: str = "jp"
    location: str = None

class VolumeRequest(BaseModel):
    volume: int
    location: str | None = None

class SessionDeleteResponse(BaseModel):
    status: str

class AnnouncementResponse(BaseModel):
    status: str
    file_path: str
    location: str

class AnnouncementTTSResponse(BaseModel):
    status: str
    text: str
    lang: str
    file_path: str
    location: str | None = None
    announcement_result: AnnouncementResponse

class VolumeResponse(BaseModel):
    status: str
    location: str
    volume: int

class AllVolumesResponse(BaseModel):
    status: str
    volumes: dict[str, list[int | None]]

def get_or_create_session(username: str) -> UserSession:
    with sessions_lock:
        if username not in sessions:
            sessions[username] = UserSession(username=username, index=len(sessions))
        return sessions[username]


@app.post("/command", tags=["Command"])
def post_command(req: CommandRequest):
    if req.username not in cfg.sys.security.USERS:
        raise HTTPException(status_code=403, detail="Unknown user")
    session = get_or_create_session(req.username)
    try:
        if 'http' in req.command:
            req.command = llm.transcribe(req.command)['content']
    except Exception as e:
        logger.error(f"Error processing command: {e} {req.command}")
    context = TaskContext(user_input=req.command, session=session, origin=req.origin, reporting=req.reporting)
    context.reply_future = Future()
    router.add_to_queue(context)
    try:
        result = context.reply_future.result(timeout=180)
    except Exception as e:
        raise HTTPException(status_code=504, detail=f"Timeout or error: {e}")
    return result

@app.delete("/session/{username}", tags=["Session"], response_model=SessionDeleteResponse)
def delete_session(username: str):
    with sessions_lock:
        session = sessions.pop(username, None)
    if session is None:
        raise HTTPException(status_code=404, detail="Session not found")
    session.stop_all_services()
    return {"status": "deleted"}


def _create_vocal(text: str, lang: str = "jp") -> str:
    try:
        if lang == "jp":
            return _create_vocal_jp(text)
        # elif lang == "fr": # TODO: need better prompt or model or STT...
        #     return _create_vocal_fr(text)
        elif lang == "en":
            return _create_vocal_jp(text)
        elif lang == "fren":
            text = _transcribe_with_llm(text, cfg.agents.translator_fren)
            return _create_vocal_jp(text)
        else:
            logger.error(f"Unsupported language: {lang}")
            return None
    except Exception as e:
        logger.exception(f"Error creating vocal: {e}")
        return None


def _create_vocal_jp(text: str) -> str:
    base = cfg.sys.tts.rstrip("/")
    try:
        r = requests.post(
            f"{base}/audio_query",
            params={"text": text, "speaker": 3},
            timeout=10,
        )
        r.raise_for_status()
        query = r.json()
        r = requests.post(
            f"{base}/synthesis",
            params={"speaker": 3},
            json=query,
            timeout=10,
        )
        r.raise_for_status()
        timestamp = int(time.time() * 1000)
        file_path = f"/tmp/vocal_jp_{timestamp}.wav"
        with open(file_path, "wb") as f:
            f.write(r.content)
        logger.info(f"Created JP vocal file: {file_path}")
        return file_path
    except Exception as e:
        logger.error(f"Error creating JP vocal: {e}")
        return None

def _transcribe_with_llm(text: str, system_prompt: str) -> str:
    try:
        response = llm.call(
            system_prompt,
            text,
            model=cfg.common.llm_gateway.model.large,
            mode='creative'
        )
        processed_text = response.get("content", text)
        logger.info(f"LLM transcription result: {text} {response}")
        return processed_text
    except Exception as e:
        logger.error(f"Error in LLM transcription: {e}")
        return text

# def _create_vocal_fr(text: str) -> str:
#     base = cfg.sys.tts.rstrip("/")
#     try:
#         processed_text = _transcribe_with_llm(text, cfg.agents.tts_furansugo)
#         processed_text = romaji_to_katakana(processed_text)
#         logger.info(f"Processed FR text for TTS: {processed_text}")
#         r = requests.post(
#             f"{base}/audio_query",
#             params={"text": processed_text, "speaker": 1},
#             timeout=10,
#         )
#         r.raise_for_status()
#         query = r.json()
#         r = requests.post(
#             f"{base}/synthesis",
#             params={"speaker": 1},
#             json=query,
#             timeout=10,
#         )
#         r.raise_for_status()
#         timestamp = int(time.time() * 1000)
#         file_path = f"/tmp/vocal_fr_{timestamp}.wav"
#         with open(file_path, "wb") as f:
#             f.write(r.content)
#         logger.info(f"Created FR vocal file: {file_path}")
#         return file_path
#     except Exception as e:
#         logger.error(f"Error creating FR vocal: {e}")
#         return None

@app.post("/play_announcement", tags=["Audio"], response_model=AnnouncementTTSResponse)
def play_announcement_with_tts(request: AnnouncementTTSRequest):
    text = request.text
    lang = request.lang
    location = request.location
    try:
        file_path = _create_vocal(text, lang)
        if not file_path:
            raise HTTPException(status_code=500, detail="Failed to generate vocal file")
        logger.info(f"Generated vocal file: {file_path}")
        announcement_request = AnnouncementRequest(
            file_path=file_path,
            location=location
        )
        result = play_announcement(announcement_request)
        return {
            "status": "success",
            "text": text,
            "lang": lang,
            "file_path": file_path,
            "location": location,
            "announcement_result": result
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.exception(f"Error in play_announcement_with_tts: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/announcement", tags=["Audio"], response_model=AnnouncementResponse)
def play_announcement(req: AnnouncementRequest):
    active_sessions = []
    with sessions_lock:
        for username, user_session in sessions.items():
            try:
                if (user_session.get_vlc_is_active() is True and
                    "Music VLC" in user_session.services):
                    vlc_manager = user_session.services["Music VLC"]
                    if (hasattr(vlc_manager, 'vlc_instance') and
                        vlc_manager.vlc_instance is not None):
                        logger.info(f"Pausing VLC for user: {username}")
                        vlc_manager.vlc_instance.handle_simple_command("TOGGLE")
                        active_sessions.append(user_session)
            except Exception as e:
                logger.error(f"Error pausing VLC for {username}: {e}")
    time.sleep(2)
    saved_volume = None
    target_sink = None

    if req.location is not None:
        target_sink = req.location
        logger.info(f"Using provided location as sink: {target_sink}")
    else:
        target_sink = _get_audio_sink()
        if target_sink is None:
            logger.error("No audio sink detected")
            raise HTTPException(status_code=503, detail="No audio sink detected")

    try:
        result = _run_pactl_command(["get-sink-volume", target_sink])
        m = re.search(r'(\d+)%', result.stdout)
        if not m:
            raise HTTPException(status_code=500, detail="Could not read current volume")
        saved_volume = int(m.group(1))
        logger.info(f"Saved volume: {saved_volume}% (sink: {target_sink})")

        _run_pactl_command(["set-sink-mute", target_sink, "0"])
        _run_pactl_command(["set-sink-volume", target_sink, "40000"])
        verify = _run_pactl_command(["get-sink-volume", target_sink])
        logger.info(f"Volume after set-sink-volume 100%: {verify.stdout.strip()}")
        if "100%" not in verify.stdout:
            logger.warning(f"Volume does not seem to be set to 100% on {target_sink}")

        if not os.path.isfile(req.file_path):
            logger.error(f"File not found: {req.file_path}")
            raise HTTPException(status_code=404, detail="Announcement file not found")

        env = _pulse_env()
        cmd = [
            "mpv",
            "--no-video",
            "--no-terminal",
            "--keep-open=no",
        ]
        if target_sink and target_sink != "@DEFAULT_SINK@":
            cmd.append(f"--audio-device=pulse/{target_sink}")
            
        cmd.append(req.file_path)
        logger.info(f"Playing announcement with command: {' '.join(cmd)}")
        
        result = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
            check=True
        )
        if result.returncode != 0:
            logger.error(f"paplay failed: {result.stderr}")
    except HTTPException:
        raise
    except Exception as e:
        logger.exception(f"Error playing announcement: {e}")
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        if saved_volume is not None and target_sink is not None:
            try:
                _run_pactl_command(["set-sink-volume", target_sink, f"{saved_volume}%"])
                logger.info(f"Volume restored to {saved_volume}% (sink: {target_sink})")
            except Exception as e:
                logger.error(f"Failed to restore volume: {e}")
        for user_session in active_sessions:
            try:
                vlc_manager = user_session.services["Music VLC"]
                logger.info(f"Resuming VLC for user: {user_session.username}")
                vlc_manager.vlc_instance.handle_simple_command("TOGGLE")
            except Exception as e:
                logger.error(f"Error resuming VLC for {user_session.username}: {e}")
    return {"status": "played", "file_path": req.file_path, "location": target_sink}


@app.get("/getVolume", tags=["Volume"], response_model=VolumeResponse)
def get_volume(location: str | None = None):
    if location is not None:
        volume = _get_remote_volume(location)
        logger.info(f"Remote volume: {volume}% (location: {location})")
        return {"status": "success", "location": location, "volume": volume}
    target_sink = _get_audio_sink()
    if target_sink is None:
        logger.error("No audio sink detected")
        raise HTTPException(status_code=503, detail="No audio sink detected")
    try:
        result = _run_pactl_command(["get-sink-volume", target_sink])
    except subprocess.CalledProcessError as e:
        logger.error(f"get-sink-volume failed: {e.stderr}")
        raise HTTPException(status_code=500, detail=f"Could not read volume: {e.stderr}")
    m = re.search(r'(\d+)%', result.stdout)
    if not m:
        raise HTTPException(status_code=500, detail="Could not parse current volume")
    volume = int(m.group(1))
    logger.info(f"Current volume: {volume}% (sink: {target_sink})")
    return {"status": "success", "location": target_sink, "volume": volume}


@app.post("/setVolume", tags=["Volume"], response_model=VolumeResponse)
def set_volume(req: VolumeRequest):
    if not (0 <= req.volume <= 100):
        raise HTTPException(status_code=400, detail="Volume must be between 0 and 100")
    if req.location is not None:
        new_volume = _set_remote_volume(req.location, req.volume)
        logger.info(f"Remote volume set to {new_volume}% (location: {req.location})")
        _record_device_volume(req.location, new_volume)
        return {"status": "success", "location": req.location, "volume": new_volume}
    target_sink = _get_audio_sink()
    if target_sink is None:
        logger.error("No audio sink detected")
        raise HTTPException(status_code=503, detail="No audio sink detected")
    try:
        _run_pactl_command(["set-sink-volume", target_sink, f"{req.volume}%"])
        verify = _run_pactl_command(["get-sink-volume", target_sink])
    except subprocess.CalledProcessError as e:
        logger.error(f"set-sink-volume failed: {e.stderr}")
        raise HTTPException(status_code=500, detail=f"Could not set volume: {e.stderr}")
    m = re.search(r'(\d+)%', verify.stdout)
    new_volume = int(m.group(1)) if m else req.volume
    logger.info(f"Volume set to {new_volume}% (sink: {target_sink})")
    _record_device_volume(_resolve_sink_name(target_sink), new_volume)
    return {"status": "success", "location": target_sink, "volume": new_volume}


@app.get("/getAllVolumes", tags=["Volume"], response_model=AllVolumesResponse)
def get_all_volumes():
    try:
        sinks = _list_sinks()
    except subprocess.CalledProcessError as e:
        logger.error(f"list short sinks failed: {e.stderr}")
        raise HTTPException(status_code=500, detail=f"Could not list sinks: {e.stderr}")

    live_volumes = {name: _read_sink_volume(name) for _, name in sinks}

    try:
        remote_volumes = _fetch_remote_device_volumes()
    except Exception as e:
        logger.error(f"Failed to fetch remote device volumes: {e}")
        remote_volumes = {}

    volumes: dict[str, list[int | None]] = {}
    with _device_volumes_lock:
        for name, current in live_volumes.items():
            entry = _device_volumes.get(name)
            if entry is None:
                _device_volumes[name] = [current, None]
                entry = _device_volumes[name]
            elif current is not None:
                entry[0] = current
            volumes[name] = list(entry)
        for name, entry in remote_volumes.items():
            _device_volumes[name] = list(entry)
            volumes[name] = list(entry)
    logger.info(f"All device volumes: {volumes}")
    return {"status": "success", "volumes": volumes}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=cfg.sys.HUB_PORT)
