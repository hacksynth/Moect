"""Windows WebView2 desktop host: native DirectWrite text and QCE UI."""
import argparse
import ctypes
import json
import os
import sys
from pathlib import Path
import webview
from core.service import Service, check_request_size
from core.version import SOURCE_URLS
from core.edge_chrome import NativeFrame
from core.paths import app_data_root
from core.window_state import DEFAULT_SIZE,MIN_SIZE,WindowPlacement
from core.windows_shell import reveal_file

BASE=Path(getattr(sys,'_MEIPASS',Path(__file__).parent))
UI=BASE/'ui-qce'


class Api:
    def __init__(self,service):self._service=service;self._window=None;self._frame=None

    def _paint_frame(self):
        from System import Action
        from System.Drawing import ColorTranslator
        color=self._service.appearance()['background']
        def paint():
            self._window.native.BackColor=ColorTranslator.FromHtml(color)
        self._window.native.Invoke(Action(paint))

    def invoke(self,action,payload=None):
        try:
            if not isinstance(action,str) or not isinstance(payload or {},dict):raise ValueError('请求无效')
            payload=payload or {}
            check_request_size(action, payload)
            svc=self._service;window=self._window
            if action.startswith('window_'):
                if action=='window_overlay':
                    if not isinstance(payload.get('active'),bool):raise ValueError('窗口遮罩状态无效')
                    # Compatibility only. The WebView now covers the full client
                    # area, so its overlay paints in one pass without native dimming.
                elif action=='window_resize':
                    edge=payload.get('edge')
                    if edge not in ('n','s','e','w','nw','ne','sw','se'):raise ValueError('窗口边缘无效')
                    from System import Action
                    window.native.Invoke(Action(lambda:self._frame.resize(edge)))
                elif action=='window_drag':
                    from System import Action
                    # ReleaseCapture must run on the HWND's owning UI thread.
                    window.native.Invoke(Action(self._frame.drag))
                elif action=='window_minimize':window.minimize()
                elif action=='window_maximize':
                    window.restore() if self._frame.isMaximized() else window.maximize()
                elif action=='window_close':window.destroy()
                elif action!='window_state':raise ValueError('不支持的窗口操作')
                return {'result':{'maximized':self._frame.isMaximized()}}
            if action in ('choose_archive','choose_output','choose_storage','choose_cache','choose_diagnostics','choose_incremental','choose_scheduled_archive'):
                folders=window.create_file_dialog(webview.FileDialog.FOLDER)
                if not folders:return {'result':{'cancelled':True}}
                if action=='choose_output':
                    result=svc.set_export_directory(folders[0])
                elif action=='choose_archive':result=svc.import_archive(folders[0])
                elif action=='choose_incremental':result=svc.preview_incremental(folder=folders[0],request=payload.get('request'))
                elif action=='choose_scheduled_archive':result=svc.scheduler.pick_folder(folders[0])
                elif action=='choose_cache':result=svc.storage_job('storage_migrate', folders[0])
                elif action=='choose_diagnostics':
                    from core.diagnostics import write_report
                    result=write_report(svc, folders[0], payload.get('id'))
                else:result=svc.add_storage(folders[0])
            elif action=='open_task_folder':
                reveal_file(svc.task_file(payload.get('id')))
                result={'ok':True}
            elif action in ('open_export','open_output'):
                if action=='open_export':
                    target=svc.task_file(payload.get('id'))
                    if target.suffix=='.db':target=target.parent
                else:
                    target=Path(svc.config['export_dir']);target.mkdir(parents=True,exist_ok=True)
                os.startfile(str(target));result={'ok':True}
            elif action=='source':
                url=SOURCE_URLS.get(payload.get('name'))
                if url:os.startfile(url)
                result={'ok':True}
            elif action=='online_open_link':
                from core.online_protocol import web_url
                os.startfile(web_url(payload.get('url')));result={'ok':True}
            elif action=='update_apply':
                result=svc.online.prepare_apply()
                window.destroy()
            elif action=='mcp_config':
                executable=Path(sys.executable)
                if getattr(sys,'frozen',False):
                    command=executable.with_name('MoectMCP.exe')
                    args=[]
                else:
                    command=executable.with_name('python.exe')
                    script=BASE/'mcp_server.py'
                    if not script.is_file():return {'result':None}
                    args=[str(script)]
                data_dir=svc.root.resolve()
                if data_dir!=app_data_root().resolve():
                    args.extend(['--data-dir',str(data_dir)])
                result={'command':str(command),'args':args} if command.is_file() else None
            else:
                result=svc.call(action,payload)
                if action=='settings':
                    self._paint_frame()
            return {'result':result}
        except Exception as exc:return {'error':str(exc)[:240] or '操作失败'}

    def _install_frame(self):
        from System import Action
        from System.Drawing import Icon,ColorTranslator
        from System.Windows.Forms import Padding
        def install():
            form=self._window.native
            form.BackColor=ColorTranslator.FromHtml(self._service.appearance()['background'])
            self._frame=NativeFrame(form.Handle.ToInt64())
            self._frame.hideBorder()
            self._placement=WindowPlacement(form,self._service,self._frame)
            # Fill every client pixel. User-driven edge input is forwarded to
            # Windows' native sizing loop, preserving snap, DPI and min sizes.
            form.Padding=Padding(0)
            def resize(*_):
                if not form.webview.IsDisposed and form.webview.CoreWebView2 is not None:
                    state=json.dumps({'maximized':self._frame.isMaximized()})
                    form.webview.CoreWebView2.ExecuteScriptAsync('window.dispatchEvent(new CustomEvent("wce-window-state",{detail:'+state+'}));')
            self._resize_handler=resize
            form.Resize+=resize
            form.DpiChanged+=resize
            resize()
            def browser_ready(*_):
                core=form.webview.CoreWebView2
                if core is None:return
                try:
                    core.Settings.IsNonClientRegionSupportEnabled=True
                    script='window.__wceNativeRegions=true;'
                except Exception:
                    # The UI-thread bridge above remains the fallback for old
                    # WebView2 SDKs; modern runtimes use native CSS hit testing.
                    script='window.__wceNativeRegions=false;'
                core.AddScriptToExecuteOnDocumentCreatedAsync(script)
                core.ExecuteScriptAsync(script)
                if core.Source and core.Source.startswith('file:'):core.Reload()
            self._browser_ready_handler=browser_ready
            form.webview.CoreWebView2InitializationCompleted+=browser_ready
            if form.webview.CoreWebView2 is not None:browser_ready()
            icon=BASE/'ui-qce/icon.ico'
            if icon.exists():form.Icon=Icon(str(icon))
        self._window.native.Invoke(Action(install))


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--demo',action='store_true')
    parser.add_argument('--data-dir');parser.add_argument('--smoke');parser.add_argument('--self-check')
    args=parser.parse_args()
    if args.self_check:
        from core.selfcheck import run
        return run(args.self_check)
    # Select monitor-native physical pixels before creating any HWND.
    ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    try:
        service=Service(BASE/'ui', args.data_dir, True)
    except OSError as exc:
        ctypes.windll.user32.MessageBoxW(None, str(exc), 'Moect 启动失败', 0x10)
        return 1
    try:
        return run_window(args, service)
    finally:
        service.shutdown()


def run_window(args, service):
    if args.demo:service.demo()
    elif not args.smoke:service.start_scheduler()
    api=Api(service)
    window=webview.create_window('Moect · 聊天记录归档',(UI/'index.html').as_uri(),
        js_api=api,width=DEFAULT_SIZE[0],height=DEFAULT_SIZE[1],min_size=MIN_SIZE,frameless=True,
        easy_drag=False,shadow=True,background_color=service.appearance()['background'])
    api._window=window
    window.events.before_show+=api._install_frame
    def closing():
        if any(t['status'] in ('running','queued') for t in service.config['tasks']):
            if not window.create_confirmation_dialog('退出软件','仍有任务正在处理，退出会取消任务。是否退出？'):return False
        return True
    window.events.closing+=closing
    window.events.closed+=service.shutdown
    def launch():
        if args.smoke:
            if not window.events._pywebviewready.wait(30):return
            from tests.edge_smoke import run
            run(window,api,Path(args.smoke))
    try:
        webview.start(launch,gui='edgechromium',private_mode=True,http_server=False,
                      storage_path=str(service.root/'webview2'))
    except RuntimeError as error:
        if not str(error).startswith('Failed to resolve Python.Runtime.Loader.Initialize from '):
            raise
        ctypes.windll.user32.MessageBoxW(None,
            '无法加载 Moect 的界面组件 Python.Runtime.dll。\n\n'
            '如果使用便携版，请右键官方下载的 ZIP，打开「属性」。如果有「解除锁定」，勾选并应用后，'
            '再完整解压到一个新文件夹。也可以试试安装版。\n\n'
            '如果仍无法启动，请检查 _internal\\pythonnet\\runtime\\Python.Runtime.dll 是否存在，'
            '并在反馈时附上 Windows 版本和安装版或便携版。',
            'Moect 启动失败', 0x10)
        return 1
    return 0


if __name__=='__main__':sys.exit(main())
