from typing import Optional, Tuple
import base64
import re
import shlex
import subprocess
import logging
import time

from device.adb_shell import AdbShellError, PersistentAdbShell
from utils.step_timing import now, png_size

# md5 of zero bytes: what ``screencap | md5sum`` prints when screencap produced nothing.
EMPTY_MD5 = 'd41d8cd98f00b204e9800998ecf8427e'


class ADBController:
    """Wrap Android device operations exposed through ADB."""
    
    def __init__(self, device_id: str = None, persistent_shell: bool = True, max_shell_failures: int = 2):
        """Initialize the ADB controller.
        
        Args:
            device_id: Device ID as an IP:port address or ADB serial number.
            persistent_shell: Send shell commands through one long-lived ``adb shell``
                instead of one adb process per command. Falls back per command.
            max_shell_failures: Consecutive persistent-shell failures after which it
                is disabled for the rest of the session.
        """
        self.device_id = device_id
        self.logger = logging.getLogger(__name__)
        self.last_screenshot_stats = None
        self._check_connection()
        self._shell = PersistentAdbShell(device_id) if persistent_shell else None
        self._shell_failures = 0
        self.max_shell_failures = max_shell_failures
        self.shell_stats = {'persistent_ok': 0, 'persistent_failed': 0, 'fallback': 0}
    
    def _check_connection(self) -> bool:
        """Check the device connection."""
        try:
            if ':' in self.device_id:
                result = subprocess.run(
                    ['adb', 'connect', self.device_id],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                if result.returncode != 0:
                    message = result.stderr.strip() or result.stdout.strip()
                    raise ConnectionError(f"设备连接失败: {message}")
            state = subprocess.run(
                ['adb', '-s', self.device_id, 'get-state'],
                check=False,
                capture_output=True,
                text=True,
                timeout=10,
            )
            if state.returncode != 0 or state.stdout.strip() != 'device':
                message = state.stderr.strip() or state.stdout.strip()
                raise ConnectionError(f"设备不可用: {message}")
            self.logger.info(f"设备连接成功: {self.device_id}")
            return True
        except subprocess.TimeoutExpired:
            raise ConnectionError(f"设备连接超时: {self.device_id}")
        except Exception as e:
            raise ConnectionError(f"ADB 连接失败: {str(e)}") from e

    def close(self):
        if self._shell is not None:
            self._shell.close()

    def _base_cmd(self) -> list:
        cmd = ['adb']
        if self.device_id:
            cmd.extend(['-s', self.device_id])
        return cmd

    def _shell_command(self, cmd: list) -> Optional[str]:
        """Return the device-side command line of an ``adb [-s id] shell ...`` argv.

        adb joins shell arguments with single spaces and lets the device shell parse
        the result, so the joined string is exactly what the device would run.
        """
        prefix = self._base_cmd() + ['shell']
        if len(cmd) <= len(prefix) or cmd[:len(prefix)] != prefix:
            return None
        return ' '.join(cmd[len(prefix):])

    def _try_persistent(self, command: str, timeout: float) -> Optional[Tuple[int, str]]:
        """Run via the persistent shell; ``None`` means the caller must use the old path."""
        shell = self._shell
        if shell is None:
            return None
        try:
            result = shell.run(command, timeout)
        except AdbShellError as error:
            self._shell_failures += 1
            self.shell_stats['persistent_failed'] += 1
            if self._shell_failures >= self.max_shell_failures:
                self.logger.warning("adb-shell: disabled after %d consecutive failures (%s); "
                                    "using one adb process per command", self._shell_failures, error)
                shell.close()
                self._shell = None
            else:
                self.logger.warning("adb-shell: failed (%s); falling back for this command, "
                                    "will reopen on the next one", error)
            return None
        self._shell_failures = 0
        self.shell_stats['persistent_ok'] += 1
        return result

    def _query(self, command: str, timeout: float) -> Optional[str]:
        """Read-only shell query. Returns stdout, or ``None`` on any failure."""
        result = self._try_persistent(command, timeout)
        if result is not None:
            status, output = result
            return output if status == 0 else None
        try:
            completed = subprocess.run(self._base_cmd() + ['shell', command], check=False,
                                       capture_output=True, timeout=timeout)
        except Exception:
            return None
        if completed.returncode != 0:
            return None
        return completed.stdout.decode('utf-8', errors='replace')

    def screen_hash(self, timeout: float = 3.0) -> Optional[str]:
        """md5 of the raw framebuffer computed on the device; only the hash crosses USB."""
        output = self._query('screencap | md5sum', timeout)
        match = re.match(r'\s*([0-9a-f]{32})\b', output or '')
        if not match or match.group(1) == EMPTY_MD5:
            return None
        return match.group(1)

    def foreground_window(self, timeout: float = 3.0) -> Optional[str]:
        """The focused-window line(s) from ``dumpsys window``, or ``None`` if unknown."""
        output = self._query('dumpsys window | grep mCurrentFocus', timeout)
        lines = [line.strip() for line in (output or '').splitlines() if 'mCurrentFocus' in line]
        return ' | '.join(lines) or None

    def _execute_adb_command(self, cmd: list, operation: str, retry: int = 2) -> bool:
        """Run an ADB command with retries.
        
        Shell commands go through the persistent shell first; any failure (including
        a non-zero exit status) falls through to the original per-process loop.

        Args:
            cmd: ADB command arguments.
            operation: Operation description.
            retry: Number of retries.
            
        Returns:
            Whether the operation succeeded.
        """
        command = self._shell_command(cmd) if self._shell is not None else None
        if command is not None:
            self.logger.info(f"输入指令: {cmd}")
            result = self._try_persistent(command, timeout=10)
            if result is not None:
                status, output = result
                if status == 0:
                    return True
                self.logger.warning("adb-shell: %s exit status %d (%s); retrying via adb process",
                                    operation, status, output.strip()[:200])
            self.shell_stats['fallback'] += 1
        for attempt in range(retry + 1):
            try:
                self.logger.info(f"输入指令: {cmd}")
                result = subprocess.run(cmd, check=True, capture_output=True, timeout=10)
                return True
            except subprocess.TimeoutExpired:
                self.logger.warning(f"{operation} 超时 (尝试 {attempt + 1}/{retry + 1})")
                if attempt < retry:
                    time.sleep(1)
            except subprocess.CalledProcessError as e:
                self.logger.error(f"{operation} 失败: {e.stderr.decode() if e.stderr else str(e)}")
                if attempt < retry:
                    time.sleep(1)
            except Exception as e:
                self.logger.error(f"{operation} 异常: {str(e)}")
                break
        return False

    def tap(self, x: int, y: int) -> bool:
        """Tap a screen position.
        
        Args:
            x: Horizontal coordinate.
            y: Vertical coordinate.
            
        Returns:
            Whether the operation succeeded.
        """
        cmd = ['adb']
        if self.device_id:
            cmd.extend(['-s', self.device_id])
        cmd.extend(['shell', 'input', 'tap', str(x), str(y)])
        return self._execute_adb_command(cmd, f"点击({x},{y})")

    def double_tap(self, x: int, y: int) -> bool:
        if self._shell is not None:
            tap = self._base_cmd() + ['shell', 'input', 'tap', str(x), str(y)]
            self.logger.info(f"输入指令: {tap}")
            self.logger.info(f"输入指令: {tap}")
            result = self._try_persistent(f'input tap {x} {y}; sleep 0.1; input tap {x} {y}', timeout=20)
            if result is not None and result[0] == 0:
                return True
            self.shell_stats['fallback'] += 1
        if not self.tap(x, y):
            return False
        time.sleep(0.1)
        return self.tap(x, y)

    def swipe(self, start_x: int, start_y: int, end_x: int, end_y: int, duration: int = 1000) -> bool:
        """Perform a swipe gesture.
        
        Args:
            start_x: Start horizontal coordinate.
            start_y: Start vertical coordinate.
            end_x: End horizontal coordinate.
            end_y: End vertical coordinate.
            duration: Swipe duration in milliseconds.
            
        Returns:
            Whether the operation succeeded.
        """
        dist_sq = (start_x - end_x) ** 2 + (start_y - end_y) ** 2
        duration_ms = int(dist_sq / 1000)
        duration = max(1000, min(duration_ms, 2000))
        
        cmd = ['adb']
        if self.device_id:
            cmd.extend(['-s', self.device_id])
        cmd.extend(['shell', 'input', 'swipe', 
                   str(start_x), str(start_y), 
                   str(end_x), str(end_y), 
                   str(duration)])
        return self._execute_adb_command(cmd, f"滑动({start_x},{start_y})->({end_x},{end_y})")

    def clear_input_field(self) -> None:
        """Clear the active input field."""
        cmd = ['adb', '-s', self.device_id, 'shell', 'am', 'broadcast', '-a', 'ADB_CLEAR_TEXT']
        subprocess.run(cmd, capture_output=True, text=True)

    def input_text(self, text: str, clear_first: bool = True) -> bool:
        """Enter text.
        
        Args:
            text: Text to enter.
            clear_first: Whether to clear the input field first. Defaults to True.
            
        Returns:
            Whether the operation succeeded.
        """
        # The device shell re-parses the joined adb arguments, so the text must be one
        # quoted word; otherwise spaces split it and shell metacharacters are executed.
        message = shlex.quote(text)
        if self._shell is not None:
            command = f'am broadcast -a ADB_INPUT_TEXT --es msg {message}'
            if clear_first:
                command = 'am broadcast -a ADB_CLEAR_TEXT; ' + command
            result = self._try_persistent(command, timeout=10 if clear_first else 5)
            if result is not None and result[0] == 0:
                self.logger.info(f"输入文本: {text}")
                return True
            self.shell_stats['fallback'] += 1
        try:
            if clear_first:
                self.clear_input_field()
            
            cmd = [
                'adb', '-s', self.device_id, 'shell', 'am', 'broadcast',
                '-a', 'ADB_INPUT_TEXT', '--es', 'msg', message,
            ]
            subprocess.run(cmd, check=True, capture_output=True, timeout=5)
            self.logger.info(f"输入文本: {text}")
            return True
        except subprocess.TimeoutExpired:
            self.logger.error(f"输入文本超时: {text}")
            return False
        except subprocess.CalledProcessError as e:
            self.logger.error(f"输入文本失败: {e}")
            return False

    def screenshot(self, retry: int = 2) -> Optional[str]:
        """Capture the screen and return a Base64-encoded image.
        
        Args:
            retry: Number of retries.
            
        Returns:
            A Base64-encoded image string, or None on failure.
        """
        started = now()
        stats = {'attempts': 0, 'capture_s': 0.0, 'encode_s': 0.0, 'bytes': 0, 'width': None, 'height': None}
        self.last_screenshot_stats = stats
        for attempt in range(retry + 1):
            try:
                stats['attempts'] = attempt + 1
                cmd = ['adb']
                if self.device_id:
                    cmd.extend(['-s', self.device_id])
                cmd.extend(['shell', 'screencap', '-p'])
                screenshot_bytes = subprocess.run(cmd, check=False, capture_output=True, timeout=30)
                stats['capture_s'] = now() - started
                if screenshot_bytes.returncode == 0 and screenshot_bytes.stdout:
                    encode_started = now()
                    encoded = base64.b64encode(screenshot_bytes.stdout).decode('utf-8')
                    stats['encode_s'] = now() - encode_started
                    stats['bytes'] = len(screenshot_bytes.stdout)
                    size = png_size(screenshot_bytes.stdout)
                    if size:
                        stats['width'], stats['height'] = size
                    return encoded
                self.logger.warning(f"截图失败 (尝试 {attempt + 1}/{retry + 1})")
                if attempt < retry:
                    time.sleep(1)
            except subprocess.TimeoutExpired:
                self.logger.warning(f"截图超时 (尝试 {attempt + 1}/{retry + 1})")
                if attempt < retry:
                    time.sleep(1)
            except Exception as e:
                self.logger.error(f"截图异常: {str(e)}")
                break
        stats['capture_s'] = now() - started
        return None

    def get_screenshot_to_album(self) -> bool:
        directory_command = ['adb']
        if self.device_id:
            directory_command.extend(['-s', self.device_id])
        directory_command.extend(['shell', 'mkdir', '-p', '/sdcard/DCIM/Camera'])
        if not self._execute_adb_command(directory_command, '创建相册目录'):
            return False
        screenshot_path = f'/sdcard/DCIM/Camera/screenshot_{int(time.time())}.png'
        screenshot_command = ['adb']
        if self.device_id:
            screenshot_command.extend(['-s', self.device_id])
        screenshot_command.extend(['shell', 'screencap', '-p', screenshot_path])
        return self._execute_adb_command(screenshot_command, f'保存截图({screenshot_path})')
    
    def open_url(self, url: str) -> bool:
        """Open a URL.
        
        Args:
            url: URL to open.
        """
        cmd = ['adb']
        if self.device_id:
            cmd.extend(['-s', self.device_id])
        cmd.extend(['shell', 'am', 'start', '-S', '-d', url])
        return self._execute_adb_command(cmd, f"打开URL({url})")
        
    def presshome(self) -> bool:
        """Return to the home screen."""
        cmd = ['adb']
        if self.device_id:
            cmd.extend(['-s', self.device_id])
        cmd.extend(['shell', 'input', 'keyevent', '3'])
        return self._execute_adb_command(cmd, "按Home键")

    def pressback(self) -> bool:
        """Press the Back key."""
        cmd = ['adb']
        if self.device_id:
            cmd.extend(['-s', self.device_id])
        cmd.extend(['shell', 'input', 'keyevent', 'KEYCODE_BACK'])
        return self._execute_adb_command(cmd, "按返回键")
        
    def longpress(self, x: int, y: int, duration: int = 500) -> bool:
        """Long-press a screen position.
        
        Args:
            x: Horizontal coordinate.
            y: Vertical coordinate.
            duration: Long-press duration in milliseconds.
        """
        cmd = ['adb']
        if self.device_id:
            cmd.extend(['-s', self.device_id])
        cmd.extend(['shell', 'input', 'swipe', str(x), str(y), str(x), str(y), str(duration)])
        return self._execute_adb_command(cmd, f"长按({x},{y})")
            
    def pressmenu(self) -> bool:
        """Press the recent-apps key."""
        cmd = ['adb']
        if self.device_id:
            cmd.extend(['-s', self.device_id])
        cmd.extend(['shell', 'input', 'keyevent', 'KEYCODE_APP_SWITCH'])
        return self._execute_adb_command(cmd, "按最近应用键")

    def pressenter(self) -> bool:
        """Press the Enter key."""
        cmd = ['adb']
        if self.device_id:
            cmd.extend(['-s', self.device_id])
        cmd.extend(['shell', 'input', 'keyevent', 'KEYCODE_ENTER'])
        return self._execute_adb_command(cmd, "按回车键")

    def launch_app(self, package_or_activity: str) -> bool:
        """Launch an application.
        
        Args:
            package_or_activity: Package name or package/activity name.
                - First try Monkey with only the package name.
                - If that fails and activity data is available, try ``am start``.
        """
        # Extract the package name before the slash.
        if '/' in package_or_activity:
            package_name = package_or_activity.split('/')[0]
        else:
            package_name = package_or_activity
        
        # Try to launch the package with Monkey first.
        cmd = ['adb']
        if self.device_id:
            cmd.extend(['-s', self.device_id])
        cmd.extend([
            "shell", "monkey", "-p", package_name,
            "-c", "android.intent.category.LAUNCHER", "1"
        ])
        
        if self._execute_adb_command(cmd, f"启动应用(monkey: {package_name})"):
            return True
        
        # If Monkey fails and a full activity is available, try am start.
        if '/' in package_or_activity:
            self.logger.info(f"monkey启动失败，尝试am start方式启动")
            cmd = ['adb']
            if self.device_id:
                cmd.extend(['-s', self.device_id])
            cmd.extend(['shell', 'am', 'start', '-n', package_or_activity])
            return self._execute_adb_command(cmd, f"启动应用(am start: {package_or_activity})")
        
        return False
