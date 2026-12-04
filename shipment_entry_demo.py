"""Local-only synthetic entry/report acceptance. No production data or carrier IO."""
import argparse
import os
import socket
import tempfile
import time
import urllib.request
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

os.environ["SCENTPOOL_SESSION_SECURE"] = "0"
os.environ["SCENTPOOL_TRACKING_AUTO"] = "0"
import server
from database import Database, APP_TZ
from datetime import datetime
from fulfillment_reports_test import seed, configure, shipment


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8884)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="shipment-entry-demo-") as directory:
        db = Database(str(Path(directory)/"synthetic.db")); users=seed(db); configure(db,users)
        for i, name in enumerate(("雨林苔藓", "雨林古檀", "长名称多商品显示验证"*5)):
            db.upsert_product({"barcode":f"0000{i}","name":name,"category":"线香","price":"1.00"})
        today=datetime.now(APP_TZ).date().isoformat()
        shipment(db,users,"LOCAL-BANNA","banna",day=today,quantity=2)
        shipment(db,users,"LOCAL-KUNMING","kunming",day=today,quantity=3)
        shipment(db,users,"LOCAL-TEAM",user="team",day=today,quantity=4,special=True)
        server.DB=db
        modes={}
        class Handler(server.Handler):
            def log_message(self,*_args): pass
            def do_GET(self):
                path=urlsplit(self.path).path
                if path=="/demo":
                    self.send_bytes('''<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>发货操作提速 · 本地测试</title>
<style>body{font:16px system-ui;max-width:850px;margin:24px auto;padding:20px;line-height:1.8}section{border:1px solid #ddd;border-radius:16px;padding:20px;margin:16px 0}a{display:inline-block;background:#06f;color:white;padding:10px;border-radius:8px;text-decoration:none}</style>
<h1>三个本地合成案例</h1><p>仅本机临时数据，已封锁快递服务，不影响真实订单。</p>
<section><h2>1. 近期记录慢 8 秒</h2><p>记录还在读取时，立即切换分类、选择多个商品、增减明细并填写长地址；不必等记录完成。</p><a href="/demo/slow">进入普通发货</a></section>
<section><h2>2. 近期记录失败</h2><p>失败提示与重试按钮仅在记录区；填单、选择商品和提交本地合成订单仍可用。</p><a href="/demo/failure">查看失败案例</a></section>
<section><h2>3. 双渠道统计</h2><p>今日版纳 1 单／2 件，昆明 2 单／7 件正式商品＋2 件物料。筛选、分页、明细及四表导出保持原口径。</p><a href="/demo/report">查看合成统计</a></section></html>'''.encode(),"text/html; charset=utf-8"); return
                if path in {"/demo/slow","/demo/failure","/demo/report"}:
                    mode=path.rsplit("/",1)[-1]
                    token=db.create_session(users["admin" if mode=="report" else "store"]["id"])
                    modes[token]=mode
                    self.send_response(302); self.send_header("Location","/reports/fulfillment" if mode=="report" else "/submit")
                    self.send_header("Set-Cookie",self.session_cookie(token));self.send_header("Content-Length","0");self.end_headers();return
                if path=="/api/shipments":
                    cookie=self.headers.get("Cookie","")
                    mode=next((v for k,v in modes.items() if k in cookie),"")
                    if mode=="slow": time.sleep(8)
                    if mode=="failure": self.error_json("合成读取失败",503);return
                super().do_GET()
            def do_POST(self):
                if urlsplit(self.path).path not in {"/api/shipments","/api/logout","/api/login"}:
                    self.error_json("本地预览不允许取号、取消、打印或物流查询。",403);return
                super().do_POST()
        def blocked(*_a,**_kw): raise RuntimeError("Local synthetic demo blocks external IO")
        with patch.object(urllib.request,"urlopen",blocked),patch.object(socket,"create_connection",blocked):
            httpd=server.FixedThreadPoolHTTPServer(("127.0.0.1",args.port),Handler,8)
            print(f"Local synthetic demo: http://127.0.0.1:{args.port}/demo",flush=True)
            try: httpd.serve_forever()
            except KeyboardInterrupt: pass
            finally: httpd.server_close()


if __name__=="__main__": main()
