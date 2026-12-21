import queue
import threading
import json
import time
import importlib
from concurrent.futures import Future
from common.conf_manager import cfg, CfgConfig, Utils
from common.llm_client import llm
from tools.task_context import TaskContext
import copy
import logging

logger = logging.getLogger(__name__)

class RouterLLM:
    """RouterLLM
    
    Role: Manages LLM routing, plugin registration, and command queue processing.
    
    Methods:
        __init__(self) : Initialize router with service registry and start inference loop.
        add_to_queue(self, context) : Add a TaskContext to the command queue.
        _initialize_service_registry(self) : Initialize service registry from loaded plugins.
        execute_native(self, context) : Execute native format commands.
        get_location(self, context) : Get/clean location using LLM agent.
        bypass_location(self, context) : Check if user input bypasses location.
        bypass_router(self, context) : Check if user input bypasses router.
        select_plugin(self, context) : Select plugin based on user input.
        select_and_execute(self, context, callback_internal_request_api) : Select plugin and execute it.
        callback_internal_request_api(self, context) : Handle internal API requests.
        inference_loop(self) : Main inference loop for processing commands.
        start(self) : Start the inference thread.
        stop(self) : Stop the inference thread.
    """
    def __init__(self):
        self.command_queue = queue.Queue()
        self.service_registry = {}
        self.is_running = True
        self.test = False
        self.plugins = ['home_automation', 'music_vlc']
        self._initialize_service_registry()
        self.start()
        self.duration_load = 0
        self.duration_inference = 0
        self.call_counter = 0

    def add_to_queue(self, context):
        if isinstance(context, TaskContext):
            self.command_queue.put(context)

    def _initialize_service_registry(self):
        for i, plugin_name in enumerate(self.plugins, start=1):
            try:
                module_path = f"plugins.{plugin_name}.service"
                module = importlib.import_module(module_path)
                class_name = "".join([x.capitalize() for x in plugin_name.split('_')]) + "Service"
                if hasattr(module, class_name):
                    cfg_final = CfgConfig()
                    plugin_obj = getattr(cfg, plugin_name, None)
                    if plugin_obj:
                        vars(cfg_final).update(copy.deepcopy(vars(plugin_obj)))
                    plugin_obj_2 = getattr(cfg, plugin_name.upper(), None)
                    if plugin_obj_2:
                        vars(cfg_final).update(copy.deepcopy(vars(plugin_obj_2)))
                    cfg_final.RETURN_CODE = copy.deepcopy(cfg.RETURN_CODE)
                    cfg_final.config_dir = cfg.config_dir
                    cfg_final.common = copy.deepcopy(cfg.common)
                    cfg_final.agents = cfg.agents
                    service_class = getattr(module, class_name)
                    instance = service_class(cfg_final)
                    self.service_registry[plugin_name.lower()] = instance
                else:
                    logger.info(f"  [!] Class {class_name} not found in {module_path}")

            except Exception as e:
                logger.error(f"  [!] Failed to load {plugin_name}: {e}")

    def execute_native(self, context):
        parts = context.user_input.lstrip('@').split(';-;', 3)
        Utils.send_discord_notification(f'A.L.I.S.U will execute : {context.user_input}', channel="notify-tmp")
        if len(parts) < 4:
            logger.info(f"[!] Native Format Error: {context.user_input}")
            context.return_code = cfg.RETURN_CODE.ERR_INVALID_ARGUMENT
            context.result = "FORMAT_ERROR"
            return context._archive_and_rename()

        plugin_name = parts[0]
        context.category = plugin_name.upper()
        context.location = parts[1] if parts[1] else "Unknown"
        context.sub_category = parts[2].upper()
        context.result   = parts[3]
        service_instance = self.service_registry.get(plugin_name.lower())
        if service_instance and hasattr(service_instance, 'execute_native'):
            try:
                context.return_code = service_instance.execute_native(context)
            except Exception as e:
                logger.error(f"[!] Service {plugin_name} execute_native failed: {e}")
                context.return_code = cfg.RETURN_CODE.ERR
        else:
            context.return_code = cfg.RETURN_CODE.ERR
        return context._archive_and_rename()

    def get_location(self, context):
        if cfg.no_bypass and self.bypass_location(context):
            return

        local_res = llm.call(cfg.agents.locate, context.user_input, model=cfg.common.llm_gateway.model.small)
        result_extracted = json.loads(local_res['content'])
        if result_extracted.get('cleaned_command') != 'none':
            context.location = result_extracted.get('location')
        context.add_step('LOCATION_CLEANER_AGENT', result_extracted)
        return

    def bypass_location(self, context):
        user_input_lower = context.user_input.lower()
        for keyword in cfg.sys.BYPASS_ALL:
            if keyword.lower() in user_input_lower:
                context.location = "ALL"
                context.add_step('bypass_location', {'location': "ALL", 'bypass': 1}, True)
                return True

        for keyword in cfg.sys.REPLACE_LOCATIONS:
            if keyword.lower() in user_input_lower:
                context.location = keyword
                context.add_step('bypass_location', {'location': keyword, 'bypass': 1}, True)
                return True
        return False

    def bypass_router(self, context):
        user_input_lower = context.user_input.lower()

        for plugin_name in self.plugins:
            plugin_obj = getattr(cfg, plugin_name, None)
            if not plugin_obj:
                continue
            bypass_router = plugin_obj.config.BYPASS_ROUTER
            if isinstance(bypass_router, list):
                for keyword in bypass_router:
                    if keyword in user_input_lower:
                        return {'plugin': plugin_name, 'bypass': 1}
            else:
                dico_tmp = bypass_router._to_dict_recursive(bypass_router)
                for category, keywords in dico_tmp.items():
                    for keyword in keywords:
                        if keyword in user_input_lower:
                            return {'plugin': plugin_name, 'bypass': 1}
        return None

    def select_plugin(self, context):
        category_res = None
        context.category = 'UNKNOWN'
        if cfg.no_bypass:
            category_res = self.bypass_router(context)
            if category_res:
                context.category = category_res.get('plugin', 'UNKNOWN')
                context.add_step('ROUTER_AGENT', category_res, True)
        if not category_res:
            category_res = llm.call(cfg.agents.router, context.user_input, model=cfg.common.llm_gateway.model.small)
            result_extracted = json.loads(category_res['content'])
            context.add_step('ROUTER_AGENT', result_extracted)
            context.category = result_extracted.get('plugin', 'UNKNOWN')

        return context.category.lower() in self.plugins

    def select_and_execute(self, context):
        context.start = time.time()
        try:
            if not self.select_plugin(context):
                context.return_code = cfg.RETURN_CODE.ERR
                return context._archive_and_rename()
            plugin_obj = getattr(cfg, context.category.lower(), None)
            if plugin_obj.config.USE_LOCATION:
                self.get_location(context)
        except Exception as e:
            logger.error(f"[!] LLM execution failed: {e}")
            context.return_code = cfg.RETURN_CODE.ERR
            return context._archive_and_rename()

        try:
            service_instance = self.service_registry.get(context.category, None)
            if service_instance and hasattr(service_instance, 'execute'):
                return_code = service_instance.execute(context, self.callback_internal_request_api)
                context.return_code = Utils.format_result(return_code)
            else:
                context.return_code = cfg.RETURN_CODE.ERR
                logger.info(f"[!] Service {context.category} not found or missing execute method.")
  
        except Exception as e:
            logger.error(f"[!] Service {context.category} execute failed: {e}")
            return context._archive_and_rename()

        context.display_report()
        if context.reporting:
            context.report_action_status()
            context.duration = round(time.time() - context.start, 3)
            return context._archive_and_rename()
        else:
            return str(context.return_code)

    def callback_internal_request_api(self, context):
        if not context.data_request:
            return cfg.RETURN_CODE.ERR
        data = context.data_request.get("internal_api")
        if not data:
            return cfg.RETURN_CODE.ERR

        plugin_name = data["plugin"]
        service_instance = self.service_registry.get(plugin_name, None)
        if service_instance and hasattr(service_instance, 'execute_api'):
            try:
                context.return_code = service_instance.execute_api(context, data)
            except Exception as e:
                logger.error(f"[!] Service {plugin_name} callback_internal_request_api failed: {e}")
                context.return_code = cfg.RETURN_CODE.ERR
                return cfg.RETURN_CODE.ERR
        else:
            return cfg.RETURN_CODE.ERR
        return cfg.RETURN_CODE.SUCCESS

    def inference_loop(self):
        llm.call(cfg.agents.router, '', model=cfg.common.llm_gateway.model.small)
        Utils.send_discord_notification('A.L.I.S.U is ready for commands', channel="notify-tmp")
        last_activity = time.time()
        keep_alive_threshold = 240

        while self.is_running:
            try:
                context = self.command_queue.get(timeout=1.0)
                if context is None:
                    break
                last_activity = time.time()
                response_context = {}
                
                if context.user_input.startswith('@'):
                    response_context = self.execute_native(context)
                else:
                    response_context = self.select_and_execute(context)

                if cfg.debug:
                    self.duration_load += context.duration_load
                    self.duration_inference += context.duration_inference
                    self.call_counter += context.call_counter
                    logger.info(f"{'Total call_counter':<15} : {self.call_counter}")
                    logger.info(f"{'Total loadtime':<15} : {self.duration_load}")
                    logger.info(f"{'Total inference time':<15} : {self.duration_inference}")

                # json_output = json.dumps(response_context.to_dict())
                # socks = getattr(context.session, 'socks', [])
                # for s in socks:
                #     s.sendall(json_output.encode() + b"\n")q

                if context.reply_future is not None and not context.reply_future.done():
                    if context.reporting:
                        context.reply_future.set_result(response_context.to_dict())
                    elif isinstance(response_context, str):
                        context.reply_future.set_result(response_context)
                    else:
                        loger.info('?????')
                        context.reply_future.set_result('?????')
                self.command_queue.task_done()

            except queue.Empty:
                if time.time() - last_activity >= keep_alive_threshold:
                    last_activity = time.time()
                continue
            except Exception as e:
                logger.error(f"SERVER_ERROR in Inference Loop: {e}")
                time.sleep(1)

    def start(self):
        self.thread = threading.Thread(target=self.inference_loop, daemon=True)
        self.thread.start()

    def stop(self):
        self.is_running = False
        self.command_queue.put(None) 
        if hasattr(self, 'thread') and self.thread.is_alive():
            self.thread.join(timeout=5.0)
