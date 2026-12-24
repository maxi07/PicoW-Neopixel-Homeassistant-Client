"""
REST API Server for NeoPixel Controller
Provides HTTP endpoints for controlling the LED strip
"""
import socket
import json
import time
from logger import Logger
from version import VERSION

logger = Logger("API")


class APIServer:
    def __init__(self, neopixel_controller, device_info, port=80, network_mgr=None, state_store=None):
        """Initialize API server"""
        self.controller = neopixel_controller
        self.device_info = device_info
        self.port = port
        self.network_mgr = network_mgr
        self.state_store = state_store
        self.socket = None
        self.running = False

    def start(self):
        """Start the API server"""
        try:
            self.socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self.socket.bind(('0.0.0.0', self.port))
            self.socket.listen(5)
            self.socket.setblocking(False)  # Non-blocking mode
            self.running = True
            logger.info("API server started on port {}".format(self.port))
            return True
        except Exception as e:
            logger.error("Failed to start API server: {}".format(e))
            return False

    def stop(self):
        """Stop the API server"""
        try:
            self.running = False
            if self.socket:
                self.socket.close()
            logger.info("API server stopped")
        except Exception as e:
            logger.error("Failed to stop API server: {}".format(e))

    def handle_requests(self):
        """Non-blocking request handler - call frequently in main loop"""
        if not self.running:
            return

        try:
            # Accept new connection (non-blocking)
            try:
                client, addr = self.socket.accept()
                client.settimeout(5.0)  # 5 second timeout for client operations
                logger.debug("Connection from {}".format(addr))
                self._handle_client(client)
            except OSError:
                # No connection available, continue
                pass
        except Exception as e:
            logger.error("Error handling request: {}".format(e))

    def _handle_client(self, client):
        """Handle individual client request"""
        try:
            # Read request
            request = client.recv(1024)

            if not request:
                client.close()
                return
            while b"\r\n\r\n" not in request:
                if len(request) >= 4096:
                    raise ValueError("Request headers too large")
                chunk = client.recv(min(1024, 4096 - len(request)))
                if not chunk:
                    raise ValueError("Incomplete request headers")
                request += chunk

            headers, body = request.split(b"\r\n\r\n", 1)
            content_length = None
            for header in headers.split(b"\r\n")[1:]:
                name, separator, value = header.partition(b":")
                if separator and name.strip().lower() == b"content-length":
                    if content_length is not None:
                        raise ValueError("Duplicate Content-Length")
                    content_length = int(value.strip())
                    if not 0 <= content_length <= 4096:
                        raise ValueError("Invalid Content-Length")
            if content_length is not None:
                while len(body) < content_length:
                    chunk = client.recv(min(1024, content_length - len(body)))
                    if not chunk:
                        raise ValueError("Incomplete request body")
                    body += chunk
                body = body[:content_length]
            request = (headers + b"\r\n\r\n" + body).decode("utf-8")

            # Parse HTTP request
            lines = request.split('\r\n')
            if len(lines) < 1:
                client.close()
                return

            request_line = lines[0].split(' ')
            if len(request_line) < 2:
                client.close()
                return

            method = request_line[0]
            path = request_line[1]

            logger.debug("{} {}".format(method, path))

            # Route request
            if method == "GET" and path == "/":
                self._handle_root(client)
            elif method == "GET" and path == "/state":
                self._handle_get_state(client)
            elif method == "GET" and path == "/info":
                self._handle_get_info(client)
            elif method == "GET" and path == "/logs":
                self._handle_get_logs(client)
            elif method == "POST" and path.startswith("/control"):
                body = self._extract_body(request)
                self._handle_control(client, body)
            else:
                self._send_response(client, 404, {"error": "Not found"})

        except ValueError as e:
            logger.warning("Invalid request: {}".format(e))
            self._send_response(client, 400, {"error": str(e)})
        except Exception as e:
            logger.error("Client handling error: {}".format(e))
            try:
                self._send_response(client, 500, {"error": "Internal server error"})
            except Exception:
                pass
        finally:
            try:
                client.close()
            except Exception:
                pass

    def _extract_body(self, request):
        """Extract JSON body from POST request"""
        try:
            parts = request.split('\r\n\r\n')
            if len(parts) >= 2:
                return parts[1]
            return ""
        except Exception:
            return ""

    def _handle_root(self, client):
        """Handle root endpoint"""
        response = {
            "device": self.device_info["name"],
            "id": self.device_info["id"],
            "version": VERSION,
            "endpoints": ["/", "/state", "/info", "/logs", "/control"]
        }
        self._send_response(client, 200, response)

    def _send_all(self, client, data, started):
        """Send a bounded block within the log transfer's total time budget."""
        data = memoryview(data)
        while data:
            remaining_ms = 5000 - time.ticks_diff(time.ticks_ms(), started)
            if remaining_ms <= 0:
                raise OSError("Log transfer timed out")
            client.settimeout(remaining_ms / 1000)
            sent = client.send(data)
            if sent is None or sent <= 0:
                raise OSError("Socket write failed")
            data = data[sent:]

    def _handle_get_logs(self, client):
        """Stream a fixed-size snapshot of the log file with bounded RAM use."""
        log_file = None
        response_started = False
        started = time.ticks_ms()
        try:
            # Wait for pending log writes, but never hold the lock during network I/O.
            Logger._lock.acquire()
            try:
                try:
                    log_file = open(logger.log_file, "rb")
                except OSError as e:
                    if not e.args or e.args[0] != 2:  # ENOENT: no warnings/errors yet
                        raise
                size = 0
                if log_file is not None:
                    log_file.seek(0, 2)
                    size = log_file.tell()
                    log_file.seek(0)
            finally:
                Logger._lock.release()

            headers = (
                "HTTP/1.1 200 OK\r\n"
                "Content-Type: text/plain; charset=utf-8\r\n"
                "Content-Length: {}\r\n"
                "Access-Control-Allow-Origin: *\r\n"
                "Cache-Control: no-store\r\n"
                "Connection: close\r\n\r\n"
            ).format(size)
            response_started = True
            self._send_all(client, headers.encode("utf-8"), started)
            remaining = size
            while remaining:
                chunk = log_file.read(min(512, remaining))
                if not chunk:
                    raise OSError("Log file ended before snapshot was sent")
                self._send_all(client, chunk, started)
                remaining -= len(chunk)
        except Exception as e:
            logger.error("Failed to stream logs: {}".format(e))
            if not response_started:
                self._send_response(client, 500, {"error": "Failed to read logs"})
        finally:
            if log_file is not None:
                try:
                    log_file.close()
                except Exception as e:
                    logger.error("Failed to close log file: {}".format(e))

    def _get_state(self):
        state = self.controller.get_state()
        if self.state_store is not None:
            state["restore_last_state"] = self.state_store.enabled
        return state

    def save_state(self, enabled=None):
        if self.state_store is not None:
            self.state_store.save(self.controller, enabled)

    def _handle_get_state(self, client):
        """Handle state request"""
        try:
            state = self._get_state()
            # Add WiFi diagnostics to state if network_mgr is available
            if self.network_mgr and "diagnostics" in state:
                state["diagnostics"]["wifi_rssi"] = self.network_mgr.get_rssi()
                state["diagnostics"]["wifi_signal_percent"] = self.network_mgr.get_signal_percent()
                state["diagnostics"]["wifi_channel"] = self.network_mgr.get_channel()
            diag = state.get('diagnostics', {})
            logger.debug("Returning state: is_on={}, brightness={}, effect={}, color=({},{},{}), current={}mA, free_mem={}, rssi={}".format(
                state.get('is_on'),
                state.get('brightness'),
                state.get('effect'),
                state.get('color', {}).get('r', 0),
                state.get('color', {}).get('g', 0),
                state.get('color', {}).get('b', 0),
                diag.get('estimated_current_ma'),
                diag.get('free_memory'),
                diag.get('wifi_rssi'),
            ))
            self._send_response(client, 200, state)
        except Exception as e:
            logger.error("Failed to get state: {}".format(e))
            self._send_response(client, 500, {"error": "Failed to get state"})

    def _handle_get_info(self, client):
        """Handle device info request"""
        import gc
        info = {
            "device": self.device_info,
            "version": VERSION,
            "capabilities": {
                "effects": [
                    "static", "rainbow", "fade", "chase",
                    "breathing", "twinkle", "scanner", "strobe"
                ],
                "num_leds": self.controller.num_leds,
                "supports_rgb": True,
                "supports_rgbw": self.controller.rgbw,
                "supports_brightness": True,
                "supports_play_once": True,
                "supports_state_restore": self.state_store is not None
            },
            "diagnostics": {
                "estimated_current_ma": self.controller.get_estimated_current_ma(),
                "free_memory": gc.mem_free(),
            }
        }
        # Add WiFi diagnostics if network_mgr is available
        if self.network_mgr:
            info["diagnostics"]["wifi_rssi"] = self.network_mgr.get_rssi()
            info["diagnostics"]["wifi_signal_percent"] = self.network_mgr.get_signal_percent()
            info["diagnostics"]["wifi_channel"] = self.network_mgr.get_channel()
        logger.debug("Returning device info: name={}, id={}, num_leds={}".format(
            self.device_info.get('name'),
            self.device_info.get('id'),
            self.controller.num_leds
        ))
        self._send_response(client, 200, info)

    def _handle_control(self, client, body):
        """Handle control command"""
        try:
            if not body:
                logger.debug("Control request with no body")
                self._send_response(client, 400, {"error": "No body provided"})
                return

            try:
                command = json.loads(body)
            except ValueError as e:
                logger.error("Invalid JSON in control request: {}".format(e))
                self._send_response(client, 400, {"error": "Invalid JSON"})
                return
            logger.debug("Control command received: {}".format(json.dumps(command)))
            restore_enabled = command.get("restore_last_state")
            if "restore_last_state" in command:
                if type(restore_enabled) is not bool or self.state_store is None:
                    logger.warning("Invalid or unsupported restore_last_state setting")
                    self._send_response(client, 400, {"error": "restore_last_state must be a supported boolean setting"})
                    return

            # Handle one-shot animation (exclusive — returns immediately)
            if "play_once" in command:
                effect = command["play_once"]
                speed = command.get("speed", 50)
                color = command.get("color", None)
                color_tuple = None
                if color:
                    color_tuple = (color.get("r", 255), color.get("g", 0), color.get("b", 0))
                logger.debug("Playing one-shot: {} (speed: {})".format(effect, speed))
                self.controller.play_once(effect, speed, color_tuple)
                self.save_state(restore_enabled)
                state = self._get_state()
                self._send_response(client, 200, {"success": True, "state": state})
                return

            if any(key in command for key in ("power", "brightness", "speed", "color", "progress", "effect")):
                self.controller.cancel_one_shot()

            # Process command
            if "power" in command:
                if command["power"] == "on":
                    logger.debug("Turning on")
                    self.controller.turn_on()
                elif command["power"] == "off":
                    logger.debug("Turning off")
                    self.controller.turn_off()

            if "brightness" in command:
                brightness = command["brightness"]
                logger.debug("Setting brightness to {}".format(brightness))
                self.controller.set_brightness(brightness)

            if "speed" in command and "effect" not in command:
                speed = command["speed"]
                logger.debug("Setting animation speed to {}".format(speed))
                self.controller.set_speed(speed)

            if "color" in command and "effect" not in command:
                color = command["color"]
                r = color.get("r", 0)
                g = color.get("g", 0)
                b = color.get("b", 0)
                logger.debug("Setting color to RGB({},{},{})".format(r, g, b))
                self.controller.set_color(r, g, b)

            # Process progress BEFORE effect so that set_effect can snap to it
            if "progress" in command:
                progress = command["progress"]
                logger.debug("Setting progress to {}".format(progress))
                self.controller.set_progress(progress)

            if "effect" in command:
                effect = command["effect"]
                speed = command.get("speed", 50)

                # Set effect color if provided
                if "color" in command:
                    color = command["color"]
                    self.controller.set_color_only((
                        color.get("r", 255),
                        color.get("g", 0),
                        color.get("b", 0)
                    ))
                    logger.debug("Setting effect '{}' with speed {} and color RGB({},{},{})".format(
                        effect, speed,
                        color.get("r", 255),
                        color.get("g", 0),
                        color.get("b", 0)
                    ))
                else:
                    logger.debug("Setting effect '{}' with speed {}".format(effect, speed))

                self.controller.set_effect(effect, speed)

            # Return updated state
            self.save_state(restore_enabled)
            state = self._get_state()
            logger.debug("Control successful, new state: is_on={}, brightness={}, effect={}".format(
                state.get('is_on'),
                state.get('brightness'),
                state.get('effect')
            ))
            self._send_response(client, 200, {"success": True, "state": state})

        except Exception as e:
            logger.error("Control error: {}".format(e))
            self._send_response(client, 500, {"error": str(e)})

    def _send_response(self, client, status_code, data):
        """Send HTTP JSON response"""
        try:
            status_messages = {
                200: "OK",
                400: "Bad Request",
                404: "Not Found",
                500: "Internal Server Error"
            }

            status_message = status_messages.get(status_code, "Unknown")
            json_data = json.dumps(data)

            response = "HTTP/1.1 {} {}\r\n".format(status_code, status_message)
            response += "Content-Type: application/json\r\n"
            response += "Content-Length: {}\r\n".format(len(json_data))
            response += "Access-Control-Allow-Origin: *\r\n"
            response += "Connection: close\r\n"
            response += "\r\n"
            response += json_data

            client.send(response.encode('utf-8'))
        except Exception as e:
            logger.error("Failed to send response: {}".format(e))
