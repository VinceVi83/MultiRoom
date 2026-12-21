from enum import Enum
import json
import time
import shutil
from pathlib import Path
from concurrent.futures import Future
from datetime import time as dt_time, datetime, timedelta
from dataclasses import dataclass, fields, asdict, field
from common.conf_manager import cfg, Utils
from common.llm_client import llm
import random
import copy
import queue
import logging

logger = logging.getLogger(__name__)

NIGHT_START = dt_time(22, 0)
NIGHT_END   = dt_time(7, 0)

def night_mode(now: datetime | None = None) -> bool:
    t = (now or datetime.now()).time()
    if NIGHT_START <= NIGHT_END:
        return NIGHT_START <= t < NIGHT_END
    return t >= NIGHT_START or t < NIGHT_END

FILE = Path(f'{cfg.config_dir}/recorded_cases.json')

def record(category, location, label, result, user_input, return_code):
    if return_code != Utils.format_result(ReturnCode.SUCCESS):
        return
    key = f"@{category};-;{location};-;{label};-;{result}"
    data = json.loads(FILE.read_text("utf-8")) if FILE.exists() else {}
    inputs = data.setdefault(key, [])
    if user_input not in inputs:
        inputs.append(user_input)
        FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True), "utf-8")

class ReturnCode(Enum):
    SUCCESS = 1
    ERR = 2
    ERR_NOT_CONNECTED = 3
    ERR_NOT_IMPLEMENTED = 4
    SUCCESS_NOTHING_TO_DO = 5
    ERR_UNKNOWN_DEVICE = 6
    ERR_INVALID_ARGUMENT = 7
    ERR_NOT_CONFIGURED = 8
    ERR_MISSING_FILE = 9
    SUCCESS_NONSENSE = 10
    NULL = 11
    DUPLICATE = 12
    ERR_FILE_NOT_FOUND = 13

cfg.RETURN_CODE = ReturnCode

@dataclass
class TaskContext:
    """Task Context Manager
    
    Role: Manages task execution context, session data, and result reporting.
    
    Methods:
        __init__(self, user_input, session=None, audio_path=None, category='NONSENSE', sub_category='NONSENSE', result='NONSENSE', duration_load=0, duration_inference=0, duration=0, location='NONSENSE', start=None, data=None, data_request=None, return_code=None, call_counter=0) : Initialize task context with input, session, and metadata.
        add_step(self, step_name, data, bypass=False) : Add a step with data to the context.
        clone_safe(self) : Create a safe clone of the context with formatted return code.
        from_json(self, json_str) : Create TaskContext instance from JSON string.
        to_dict(self) : Convert context to dictionary, excluding session.
        display_report(self, new_audio_name='None') : Display formatted dispatch report.
        add_durations(self, json_data) : Add duration metrics from JSON data.
        update_record(self, name) : Update archive record with current task data.
        _archive_and_rename(self) : Archive task files and rename with timestamp.
        report_action_status(self) : Generate and return action status report.
    """
    user_input: str
    session: any = None
    audio_path: str = None
    category: str = "NONSENSE"
    sub_category: str = "NONSENSE"
    result: str = "NONSENSE"
    duration_load: float = 0
    duration_inference: float = 0
    duration: float = 0
    duration_cmd: float = 0
    duration_report: float = 0
    duration_vocal: float = 0
    location: str = "NONSENSE"
    origin: str = None
    start: float = time.time()
    data: dict = field(default_factory=dict)
    data_request: dict = field(default_factory=dict)
    return_code: ReturnCode = cfg.RETURN_CODE.ERR
    call_counter: int = 0
    reporting : bool = True
    reply_future: Future | None = field(default=None, repr=False, compare=False)

    def add_step(self, step_name, data, bypass=False):
        self.data[step_name] = data
        if bypass:
            return
        self.add_durations(data)

    def clone_safe(self):
        self.return_code = str(self.return_code)
        data = {
            f.name: getattr(self, f.name)
            for f in fields(self)
            if f.name not in ('session', 'reply_future')
        }
        return TaskContext(**data, session=None)

    @staticmethod
    def from_json(json_str):
        data = json.loads(json_str)
        return TaskContext(**data)

    def to_dict(self):
        return {
            f.name: getattr(self, f.name)
            for f in fields(self)
            if f.name not in ('session', 'reply_future')
        }

    def _build_report_header(self):
        header = f"{'='*40}\n"
        header += f"{'DISPATCH REPORT':^40}\n"
        header += f"{'='*40}\n"
        return header

    def _build_report_metadata(self):
        call_count = self.call_counter
        input_text = self.user_input
        location = self.location
        category = self.category
        label = self.sub_category
        result = Utils.format_result(self.result)
        return_code = Utils.format_result(self.return_code)
        duration = self.duration
        metadata = (
            f"{'LLMCallCount:':<15} {call_count}\n"
            f"{'Input:':<15} {input_text}\n"
            f"{'-' * 40}\n"
            f"{'Location:':<15} {location}\n"
            f"{'Category:':<15} {category}\n"
            f"{'Label:':<15} {label}\n"
            f"{'Result:':<15} {result}\n"
            f"{'ReturnCode:':<15} {return_code}\n"
            f"{'Duration:':<15} {duration:.2f}s\n"
            f" TCmd: {self.duration_cmd:.2f}s TReport: {self.duration_report:.2f}s TVocal: {self.duration_vocal:.2f}s\n"
            f"{'='*40}"
        )
        record(category, location, label, result, input_text, return_code)
        return metadata

    def format_report(self, new_audio_name="None"):
        header = self._build_report_header()
        metadata = self._build_report_metadata()
        return header + metadata

    def display_report(self, new_audio_name="None"):
        logger.info(self.format_report(new_audio_name))

    def add_durations(self, json_data: dict):
        try:
            load_value = json_data.get('o_load', 0)
            inference_value = json_data.get('inference_time', 0)
            self.duration_load += load_value
            self.duration_inference += inference_value
            self.call_counter += 1
        except Exception:
            pass

    def update_record(self, name):
        record_path = Path(cfg.config_dir) / "Archive/record.json"
        record_path.parent.mkdir(parents=True, exist_ok=True)

        records = []
        if record_path.exists():
            try:
                with open(record_path, 'r', encoding='utf-8') as f:
                    records = json.load(f)
            except Exception:
                records = []

        success_value = "True"
        command_value = str(Utils.format_result(self.user_input))
        category_value = str(Utils.format_result(self.category))
        subcategory_value = str(Utils.format_result(self.sub_category))
        location_value = str(Utils.format_result(self.location))
        result_value = str(Utils.format_result(self.result))
        return_code_value = str(Utils.format_result(self.return_code))
        audio_path_value = str(Utils.format_result(name))

        current_data = {
            "Success":     success_value,
            "Command":     command_value,
            "Category":    category_value,
            "Subcategory": subcategory_value,
            "Location":    location_value,
            "Result":      result_value,
            "ReturnCode":  return_code_value,
            "audio_path":  audio_path_value
        }

        records.append(current_data)
        with open(record_path, 'w', encoding='utf-8') as f:
            json.dump(records, f, indent=4, ensure_ascii=False)

    def _archive_and_rename(self):
        try:
            if "NONSENSE" in [self.category, self.sub_category]:
                return self.clone_safe()
            report = self.format_report("")
            self.display_report(report)
            Utils.send_discord_notification(report)
            return self.clone_safe()

        except Exception as e:
            logger.error(f"[!] Error archiving in TaskContext : {e}")
            return self.clone_safe()

    def report_action_status(self):
        if not self.reporting:
            return "No report"
        report_input = (
            f"User Command: {self.user_input}\n"
            f"Result: {self.result}"
        )
        try:
            selected_replica = random.choice(cfg.sys.personality.TSUNDERE)
            tmp_agent = copy.deepcopy(cfg.agents.tsundere)
            tmp_agent = tmp_agent.replace('RANDOM_SENTENCE', selected_replica)
            self.duration_cmd = time.time() - self.start
            report_text = llm.call(tmp_agent, report_input, model=cfg.common.llm_gateway.model.large, mode='summarize')
            self.duration_report = time.time() - self.start - self.duration_cmd
            self.add_step('report', report_text)
            result_extracted = json.loads(report_text['content'])
            if self.origin: # tempory
                Utils.send_discord_notification(f'A.L.I.S.U : {result_extracted}', channel="notify-tmp")
                return result_extracted
            try:
                if not self.origin and not night_mode(): # tempory
                    if Utils.ping_codie():
                        Utils.code27_tts(f"{result_extracted['fr']}")
                    else:
                        vocal = Utils.create_vocal(f"{result_extracted['jp']}")
                        vocal2 = Utils.create_vocal(f"{result_extracted['en']}")
                        self.duration_vocal = time.time() - self.start - self.duration_report - self.duration_cmd
                        Utils.play_announcement(vocal)
                    Utils.send_discord_notification(f'A.L.I.S.U : {result_extracted["fr"]}', files=[vocal, vocal2], channel="notify-tmp")
            except Exception as e:
                Utils.send_discord_notification(f'A.L.I.S.U : {result_extracted}', channel="notify-tmp")
            return result_extracted

        except Exception as e:
            logger.error("Exception", e)
            if "success" in self.return_code:
                return f"Action completed: {self.user_input}."
            else:
                return "I'm sorry, I encountered an issue processing that request."
