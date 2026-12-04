#------------------------------------------------------------------------
import N10X
import threading
import queue
import json
import os
import time
import secrets
import traceback
import ctypes
from http.server import HTTPServer, ThreadingHTTPServer, BaseHTTPRequestHandler

#------------------------------------------------------------------------
# Defensive caps on search_in_project results. The editor's FindTextInFiles
# already caps match count, but these guarantee the MCP server never emits an
# oversized response (which can overrun the stdio transport and disconnect the
# server), regardless of editor behaviour or pathologically long matched lines.
_MCP_MAX_MATCHES = 1000          # max number of match entries returned
_MCP_MAX_LINE_CHARS = 500        # max chars kept from each matched line's text
_MCP_MAX_RESULT_CHARS = 200_000  # max total chars of matched-line text across all entries

#------------------------------------------------------------------------
_PID = os.getpid()
_KEY_PATH = os.path.join(os.environ['APPDATA'], '10x', 'ServerAPI.key')
_current_port = None

def _load_secret_key():
    return secrets.token_hex(32)

_SECRET_KEY = _load_secret_key()


#------------------------------------------------------------------------
def _process_exists(pid):
    try:
        import ctypes
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if handle:
            exit_code = ctypes.c_ulong()
            got_code = ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
            ctypes.windll.kernel32.CloseHandle(handle)
            return got_code and exit_code.value == STILL_ACTIVE
        return False
    except Exception:
        return True

#------------------------------------------------------------------------
def _read_instances():
    if not os.path.exists(_KEY_PATH):
        return []
    try:
        with open(_KEY_PATH, 'r') as f:
            instances = json.load(f)
        return [e for e in instances if _process_exists(e.get('pid', -1))]
    except Exception:
        return []

#------------------------------------------------------------------------
def _write_instances(instances):
    os.makedirs(os.path.dirname(_KEY_PATH), exist_ok=True)
    with open(_KEY_PATH, 'w') as f:
        json.dump(instances, f, indent=2)

#------------------------------------------------------------------------
def _upsert_instance(port, workspace, mode):
    instances = _read_instances()
    for entry in instances:
        if entry.get('pid') == _PID:
            entry['port'] = port
            entry['key'] = _SECRET_KEY
            entry['workspace'] = workspace
            entry['mode'] = mode
            break
    else:
        instances.append({'pid': _PID, 'workspace': workspace, 'port': port, 'key': _SECRET_KEY, 'mode': mode})
    _write_instances(instances)

#------------------------------------------------------------------------
def _remove_instance():
    instances = _read_instances()
    instances = [e for e in instances if e.get('pid') != _PID]
    _write_instances(instances)

# Queue for passing requests from the HTTP thread to the main thread
request_queue = queue.Queue()

#------------------------------------------------------------------------
class EditorAPIHandler(BaseHTTPRequestHandler):

    #------------------------------------------------------------------------
    def log_message(self, format, *args):
        pass  # suppress default stderr logging

    #------------------------------------------------------------------------
    def _send_json(self, result):
        self.send_response(200)
        self.send_header("Content-type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(result).encode())

    #------------------------------------------------------------------------
    def _send_ok(self, body=b"Success"):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(body)

    #------------------------------------------------------------------------
    def _check_auth(self):
        if self.headers.get('X-MCP-Secret') != _SECRET_KEY:
            self.send_response(403)
            self.end_headers()
            self.wfile.write(b"Forbidden")
            return False
        return True

    #------------------------------------------------------------------------
    def do_GET(self):
        if not self._check_auth():
            return
        try:
            if self.path == "/MCP_get_content":
                self._send_json(self._dispatch({"type": "MCP_get_content"}))
            elif self.path == "/MCP_get_selection":
                self._send_json(self._dispatch({"type": "MCP_get_selection"}))
            elif self.path == "/MCP_get_cursor_pos":
                self._send_json(self._dispatch({"type": "MCP_get_cursor_pos"}))
            elif self.path == "/MCP_get_open_files":
                self._send_json(self._dispatch({"type": "MCP_get_open_files"}))
            elif self.path == "/MCP_save_file":
                self._dispatch({"type": "MCP_save_file"})
                self._send_ok()
            elif self.path == "/MCP_get_workspace_files":
                self._send_json(self._dispatch({"type": "MCP_get_workspace_files"}))
            elif self.path == "/MCP_get_file_diagnostics":
                self._send_json(self._dispatch({"type": "MCP_get_file_diagnostics"}))
            elif self.path == "/MCP_get_build_status":
                self._send_json(self._dispatch({"type": "MCP_get_build_status"}))
            elif self.path == "/MCP_is_parsing":
                self._send_json(self._dispatch({"type": "MCP_is_parsing"}))
            elif self.path == "/MCP_get_build_results":
                self._send_json(self._dispatch({"type": "MCP_get_build_results"}))
            elif self.path == "/MCP_get_current_file":
                self._send_json(self._dispatch({"type": "MCP_get_current_file"}))
            elif self.path == "/MCP_get_editor_context":
                self._send_json(self._dispatch({"type": "MCP_get_editor_context"}))
            elif self.path == "/MCP_get_build_output":
                self._send_json(self._dispatch({"type": "MCP_get_build_output"}))
            elif self.path == "/MCP_list_commands":
                self._send_json(self._dispatch({"type": "MCP_list_commands"}))
        except (ConnectionAbortedError, BrokenPipeError, ConnectionResetError):
            pass

    #------------------------------------------------------------------------
    def do_POST(self):
        if not self._check_auth():
            return
        content_length = int(self.headers['Content-Length'])
        post_data = self.rfile.read(content_length)
        data = json.loads(post_data)

        try:
            if self.path == "/MCP_update_content":
                self._dispatch({"type": "MCP_update_content", "new_text": data.get("new_text", "")})
                self._send_ok()
            elif self.path == "/MCP_edit_range":
                self._dispatch({
                    "type": "MCP_edit_range",
                    "start_line": data.get("start_line"),
                    "end_line": data.get("end_line"),
                    "new_text": data.get("new_text", "")
                })
                self._send_ok()
            elif self.path == "/MCP_set_cursor_pos":
                self._dispatch({
                    "type": "MCP_set_cursor_pos",
                    "x": data.get("x"),
                    "y": data.get("y")
                })
                self._send_ok()
            elif self.path == "/MCP_open_file":
                self._dispatch({
                    "type": "MCP_open_file",
                    "filename": data.get("filename", ""),
                    "panel_grid_pos": data.get("panel_grid_pos"),
                    "cursor_pos": data.get("cursor_pos"),
                })
                self._send_ok()
            elif self.path == "/MCP_search_in_file":
                self._send_json(self._dispatch({
                    "type": "MCP_search_in_file",
                    "text": data.get("text", ""),
                    "case_sensitive": data.get("case_sensitive", False),
                    "is_regex": data.get("is_regex", False)
                }))
            elif self.path == "/MCP_search_in_project":
                self._send_json(self._dispatch({
                    "type": "MCP_search_in_project",
                    "text": data.get("text", ""),
                    "match_case": data.get("match_case", False),
                    "use_wildcards": data.get("use_wildcards", False),
                    "is_regex": data.get("is_regex", False)
                }))
            elif self.path == "/MCP_find_file_by_name":
                self._send_json(self._dispatch({
                    "type": "MCP_find_file_by_name",
                    "text": data.get("text", ""),
                    "match_case": data.get("match_case", False)
                }))
            elif self.path == "/MCP_get_file_text":
                self._send_json(self._dispatch({
                    "type": "MCP_get_file_text",
                    "filename": data.get("filename", "")
                }))
            elif self.path == "/MCP_save_file_by_path":
                self._dispatch({
                    "type": "MCP_save_file_by_path",
                    "filename": data.get("filename", "")
                })
                self._send_ok()
            elif self.path == "/MCP_replace_text":
                self._send_json(self._dispatch({
                    "type": "MCP_replace_text",
                    "filename": data.get("filename", ""),
                    "old_text": data.get("old_text", ""),
                    "new_text": data.get("new_text", ""),
                    "replace_all": data.get("replace_all", False)
                }))
            elif self.path == "/MCP_execute_command":
                self._send_json(self._dispatch({"type": "MCP_execute_command", "command": data.get("command", "")}))
        except (ConnectionAbortedError, BrokenPipeError, ConnectionResetError):
            pass

    #------------------------------------------------------------------------
    def _dispatch(self, request):
        """Queue a request and block until the main thread processes it."""
        event = threading.Event()
        result_box = [None]
        cancelled = [False]
        request_queue.put((request, event, result_box, cancelled, time.monotonic()))
        if not event.wait(timeout=30):
            cancelled[0] = True
            return {"error": "Request timed out — editor main thread not responding"}
        return result_box[0] if result_box[0] is not None else {"error": "No result returned"}

#------------------------------------------------------------------------
def Update():
    """Called once per frame on the main thread. Processes queued requests."""
    now = time.monotonic()
    while not request_queue.empty():
        try:
            request, event, result_box, cancelled, queued_at = request_queue.get_nowait()
        except queue.Empty:
            break

        # Skip requests from dead connections (cancelled or queued too long ago)
        if cancelled[0] or (now - queued_at) > 25:
            if not event.is_set():
                result_box[0] = {"error": "Request cancelled (connection lost)"}
                event.set()
            continue

        async_pending = False
        try:
            if request["type"] == "MCP_get_content":
                result_box[0] = {
                    "current_file": N10X.Editor.GetCurrentFilename(),
                    "content": N10X.Editor.GetFileText()
                }

            elif request["type"] == "MCP_get_selection":
                result_box[0] = {
                    "selection": N10X.Editor.GetSelection()
                }

            elif request["type"] == "MCP_get_cursor_pos":
                x, y = N10X.Editor.GetCursorPos()
                result_box[0] = {"x": x + 1, "y": y + 1}

            elif request["type"] == "MCP_get_current_file":
                result_box[0] = {"filename": N10X.Editor.GetLastFocusedFilename()}

            elif request["type"] == "MCP_get_editor_context":
                x, y = N10X.Editor.GetCursorPos()
                result_box[0] = {
                    "filename": N10X.Editor.GetLastFocusedFilename(),
                    "cursor_x": x + 1,
                    "cursor_y": y + 1,
                    "selection": N10X.Editor.GetSelection()
                }

            elif request["type"] == "MCP_get_open_files":
                result_box[0] = {"files": N10X.Editor.GetOpenFiles()}

            elif request["type"] == "MCP_set_cursor_pos":
                N10X.Editor.SetCursorPos((request["x"], request["y"]))
                result_box[0] = {}

            elif request["type"] == "MCP_update_content":
                new_text = request["new_text"]
                N10X.Editor.SetFileText(new_text)
                print(f"\n[EDITOR LOG] Text updated to: {new_text}")

            elif request["type"] == "MCP_open_file":
                pgp = request.get("panel_grid_pos")
                panel_grid_pos = (pgp[0], pgp[1]) if pgp else (-1, -1)
                cp = request.get("cursor_pos")
                cursor_pos = (cp[0], cp[1]) if cp else (-1, -1)
                N10X.Editor.OpenFile(request["filename"], panel_grid_pos,cursor_pos)
                result_box[0] = {}

            elif request["type"] == "MCP_save_file":
                N10X.Editor.SaveFile()
                result_box[0] = {}

            elif request["type"] == "MCP_get_file_text":
                result_box[0] = {"content": N10X.Editor.GetFileText(request["filename"])}

            elif request["type"] == "MCP_save_file_by_path":
                # Saves an already-open file to disk given its path (not "save as" to a new name)
                N10X.Editor.SaveFile(request["filename"])
                result_box[0] = {}

            elif request["type"] == "MCP_get_workspace_files":
                result_box[0] = {"files": N10X.Editor.GetWorkspaceFiles()}

            elif request["type"] == "MCP_search_in_file":
                matches = N10X.Editor.FindInFile(
                    request["text"],
                    request["case_sensitive"],
                    request["is_regex"]
                )
                result_box[0] = {
                    "matches": [{"x": x + 1, "y": y + 1, "line": line} for x, y, line in (matches or [])]
                }

            elif request["type"] == "MCP_edit_range":
                start_line = request["start_line"]
                end_line = request["end_line"]
                new_text = request["new_text"]
                if not new_text.endswith("\n"):
                    new_text += "\n"
                N10X.Editor.SetTextRange(start_line, end_line, new_text)
                print(f"\n[EDITOR LOG] Range {start_line}-{end_line} updated to: {new_text}")

            elif request["type"] == "MCP_search_in_project":
                def on_search_finished(results, truncated, _event=event, _result_box=result_box):
                    try:
                        matches = []
                        total_chars = 0
                        for f, ci, li, line in (results or []):
                            if len(matches) >= _MCP_MAX_MATCHES:
                                truncated = True
                                break
                            text = line if len(line) <= _MCP_MAX_LINE_CHARS else line[:_MCP_MAX_LINE_CHARS] + "..."
                            if total_chars + len(text) > _MCP_MAX_RESULT_CHARS:
                                truncated = True
                                break
                            total_chars += len(text)
                            matches.append({"filename": f, "x": ci + 1, "y": li + 1, "line": text})
                        _result_box[0] = {"matches": matches, "truncated": truncated}
                    except Exception as e:
                        _result_box[0] = {"error": str(e)}
                    finally:
                        _event.set()

                N10X.Editor.FindTextInFiles(
                    request["text"],
                    on_search_finished,
                    request["match_case"],
                    request["use_wildcards"],
                    request["is_regex"]
                )
                async_pending = True

            elif request["type"] == "MCP_find_file_by_name":
                def on_find_finished(results, _event=event, _result_box=result_box):
                    try:
                        _result_box[0] = {"files": list(results or [])}
                    except Exception as e:
                        _result_box[0] = {"error": str(e)}
                    finally:
                        _event.set()

                N10X.Editor.FindFiles(
                    request["text"],
                    on_find_finished,
                    request["match_case"]
                )
                async_pending = True

            elif request["type"] == "MCP_get_build_status":
                raw = N10X.Editor.GetBuildStatus()
                status, error_count = raw
                result_box[0] = {"status": status, "error_count": error_count}

            elif request["type"] == "MCP_is_parsing":
                result_box[0] = {"parsing": bool(N10X.Editor.IsParsing())}

            elif request["type"] == "MCP_get_build_output":
                result_box[0] = {"output": N10X.Editor.GetBuildOutput()}

            elif request["type"] == "MCP_get_build_results":
                results = N10X.Editor.GetBuildResults()
                result_box[0] = {
                    "results": [
                        {"type": t, "filename": f, "line": li + 1, "char": ci + 1, "description": desc}
                        for t, f, li, ci, desc in (results or [])
                    ]
                }

            elif request["type"] == "MCP_replace_text":
                count = N10X.Editor.ReplaceText(request["filename"], request["old_text"], request["new_text"], request.get("replace_all", False))
                if not count:
                    result_box[0] = {"error": "ReplaceText failed — old_text not found"}
                else:
                    result_box[0] = {"count": count}

            elif request["type"] == "MCP_execute_command":
                err = N10X.Editor.ExecuteCommand(request["command"])
                result_box[0] = {"error": err} if err else {}

            elif request["type"] == "MCP_get_file_diagnostics":
                def on_diag_finished(results, _event=event, _result_box=result_box):
                    try:
                        _result_box[0] = {
                            "errors": [
                                {"level": level, "line": li + 1, "char": ci + 1, "description": desc}
                                for level, li, ci, desc in (results or [])
                            ]
                        }
                    except Exception as e:
                        _result_box[0] = {"error": str(e)}
                    finally:
                        _event.set()
                N10X.Editor.GetErrorsAndWarnings(on_diag_finished)
                async_pending = True

            elif request["type"] == "MCP_list_commands":
                result_box[0] = {"commands": N10X.Editor.GetCommandList()}

        except Exception as e:

            print(f"\n[EDITOR ERROR] {e}")
            result_box[0] = {"error": str(e)}

        finally:
            if not async_pending:
                event.set()

#------------------------------------------------------------------------
def _SetThreadPriority(priority):
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetCurrentThread.restype = ctypes.c_void_p
    kernel32.SetThreadPriority.restype = ctypes.c_int
    kernel32.SetThreadPriority.argtypes = [ctypes.c_void_p, ctypes.c_int]
    handle = kernel32.GetCurrentThread()
    kernel32.SetThreadPriority(handle, priority)

#------------------------------------------------------------------------
def StartServer():
    global _current_port
    # Shut down any existing server from a previous reload
    existing = getattr(N10X, '_mcp_server', None)
    if existing is not None:
        existing.shutdown()

    _remove_instance()

    server = ThreadingHTTPServer(('localhost', 0), EditorAPIHandler)
    port = server.server_address[1]
    _current_port = port

    workspace = N10X.Editor.GetWorkspaceFilename()
    mode = "10x_notepad.exe" if N10X.Editor.GetNotepadMode() else "10x.exe"
    _upsert_instance(port, workspace, mode)

    N10X._mcp_server = server

    def _serve():
        _SetThreadPriority(0) #THREAD_PRIORITY_NORMAL
        server.serve_forever()

    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()
    print(f"Editor API listening on port {port}...")

#------------------------------------------------------------------------
def OnWorkspaceOpened():
    workspace = N10X.Editor.GetWorkspaceFilename()
    mode = "10x_notepad.exe" if N10X.Editor.GetNotepadMode() else "10x.exe"
    _upsert_instance(_current_port, workspace, mode)

#------------------------------------------------------------------------
def OnExit():
    _remove_instance()

#------------------------------------------------------------------------

N10X.Editor.AddUpdateFunction(Update)
N10X.Editor.AddOnWorkspaceOpenedFunction(OnWorkspaceOpened)
N10X.Editor.AddExitingFunction(OnExit)

StartServer()
