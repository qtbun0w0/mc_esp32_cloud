import asyncio
import json
import os
import re
import uuid
from pathlib import Path
from aiohttp import web

BASE_DIR = Path(__file__).parent.resolve()
TEMPLATE_FILE = BASE_DIR / "template.ino"
SKETCH_DIR = BASE_DIR / "build_sketch"
SKETCH_FILE = SKETCH_DIR / "build_sketch.ino"
CACHE_DIR = BASE_DIR / "build_cache"
OUTPUT_DIR = BASE_DIR / "build_output"
BIN_FILE = OUTPUT_DIR / "build_sketch.ino.bin"

FQBN = "esp32:esp32:esp32:PartitionScheme=default"

mc_ws = None
esp_ws = None
public_host = ""
compile_lock = asyncio.Lock()


async def send_mc_cmd(cmd: str):
    if mc_ws is None or mc_ws.closed:
        return
    payload = {
        "header": {
            "version": 1,
            "requestId": str(uuid.uuid4()),
            "messageType": "commandRequest",
            "messagePurpose": "commandRequest",
        },
        "body": {
            "version": 1,
            "commandLine": cmd,
            "origin": {"type": "player"},
        },
    }
    await mc_ws.send_str(json.dumps(payload))


async def mc_status(text: str):
    print(f"[STATUS] {text}")
    safe_text = text.replace('"', "'")
    await send_mc_cmd(f"title @a actionbar {safe_text}")


async def mc_chat(text: str):
    print(f"[CHAT] {text}")
    safe_text = text.replace("\n", " | ")[:220]
    await send_mc_cmd(f"say {safe_text}")


async def run_cmd(*args):
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await proc.communicate()
    return proc.returncode, stdout.decode(errors="ignore"), stderr.decode(errors="ignore")


def preprocess_code(raw_code: str):
    # 1. แปลง @@ เป็นการขึ้นบรรทัดใหม่
    code = raw_code.replace("@@", "\n")

    # 2. ดึงรายชื่อไลบรารีจากแท็ก /* @lib: Lib1, Lib2 */
    libs = []
    lib_match = re.search(r"/\*\s*@lib:\s*([^*]+)\*/", code)
    if lib_match:
        libs = [x.strip() for x in lib_match.group(1).split(",") if x.strip()]

    # 3. เปลี่ยนชื่อ setup() / loop() ของผู้ใช้เป็น userSetup() / userLoop()
    code = re.sub(r"\bvoid\s+setup\s*\(\s*\)", "void userSetup()", code)
    code = re.sub(r"\bvoid\s+loop\s*\(\s*\)", "void userLoop()", code)

    # กันกรณีผู้ใช้เขียนแค่ฟังก์ชันเดียว
    if "userSetup(" not in code:
        code += "\nvoid userSetup() {}\n"
    if "userLoop(" not in code:
        code += "\nvoid userLoop() {}\n"

    return code, libs


async def compile_and_deploy(raw_code: str, trigger_ota: bool = True):
    async with compile_lock:
        SKETCH_DIR.mkdir(exist_ok=True)
        CACHE_DIR.mkdir(exist_ok=True)
        OUTPUT_DIR.mkdir(exist_ok=True)

        user_code, libs = preprocess_code(raw_code)

        # ติดตั้งไลบรารีเพิ่มเติมอัตโนมัติ (ถ้ามีแท็ก @lib)
        if libs:
            await mc_status(f"กำลังติดตั้งไลบรารี: {', '.join(libs)}...")
            for lib in libs:
                rc, _, err = await run_cmd("arduino-cli", "lib", "install", lib)
                if rc != 0:
                    msg = f"ลงไลบรารี {lib} ไม่ผ่าน: {err.splitlines()[-1] if err else 'Unknown'}"
                    await mc_chat(msg)
                    return False, msg

        # นำโค้ดผู้ใช้ไปแทรกลงในไฟล์แม่แบบ template.ino
        template_text = TEMPLATE_FILE.read_text(encoding="utf-8")
        if "/* __USER_CODE__ */" not in template_text:
            return False, "ไม่พบจุดแทรก /* __USER_CODE__ */ ใน template.ino"

        final_sketch = template_text.replace("/* __USER_CODE__ */", user_code)
        SKETCH_FILE.write_text(final_sketch, encoding="utf-8")

        # สั่งคอมไพล์ด้วย arduino-cli (ใช้ build_cache เพื่อเร่งความเร็วรอบถัดไป)
        await mc_status("กำลังคอมไพล์ C++ เป็น .bin ...")
        rc, out, err = await run_cmd(
            "arduino-cli",
            "compile",
            "--fqbn",
            FQBN,
            "--build-path",
            str(CACHE_DIR),
            "--output-dir",
            str(OUTPUT_DIR),
            str(SKETCH_DIR),
        )

        if rc != 0:
            err_lines = [line for line in (err + "\n" + out).splitlines() if "error:" in line.lower()]
            summary = err_lines[0] if err_lines else (err.splitlines()[-1] if err else "Compile Failed")
            await mc_status("คอมไพล์ไม่ผ่าน!")
            await mc_chat(f"Compile Error: {summary}")
            return False, summary

        await mc_status("คอมไพล์ผ่านแล้ว!")

        # สั่งให้ ESP32 ดาวน์โหลดไฟล์ OTA ถ้าเชื่อมต่ออยู่
        if trigger_ota and esp_ws is not None and not esp_ws.closed and public_host:
            ota_url = f"https://{public_host}/firmware.bin?v={uuid.uuid4().hex[:6]}"
            await esp_ws.send_str(json.dumps({"type": "ota", "url": ota_url}))
            await mc_status("กำลังส่ง OTA ลง ESP32 (รอรีบูต ~10 วิ)...")
            await mc_chat("คอมไพล์สำเร็จ! กำลังแฟลชไร้สายเข้า ESP32...")
        elif trigger_ota:
            await mc_chat("คอมไพล์ .bin สำเร็จแล้ว (แต่ยังไม่พบ ESP32 เชื่อมต่ออยู่)")

        return True, str(BIN_FILE)


# Endpoint หลัก: รับได้ทั้ง WebSocket จาก Minecraft (/) และ HTTP เช็กสถานะ
async def handle_root(request):
    global mc_ws, public_host
    if request.headers.get("Upgrade", "").lower() != "websocket":
        return web.Response(text="MC-ESP32 Cloud Compile Server is running!")

    public_host = request.host
    ws = web.WebSocketResponse()
    await ws.prepare(request)
    mc_ws = ws
    print(f"[MC] Minecraft เชื่อมต่อแล้ว (Host: {public_host})")

    # สมัครรับอีเวนต์ข้อความแชทและ Command Block /say
    sub_payload = {
        "header": {
            "version": 1,
            "requestId": str(uuid.uuid4()),
            "messageType": "commandRequest",
            "messagePurpose": "subscribe",
        },
        "body": {"eventName": "PlayerMessage"},
    }
    await ws.send_str(json.dumps(sub_payload))
    await mc_chat("เชื่อมต่อ Cloud Compiler สำเร็จ! ส่งโค้ดด้วย !code ...")

    async for msg in ws:
        if msg.type == web.WSMsgType.TEXT:
            try:
                data = json.loads(msg.data)
                header = data.get("header", {})
                body = data.get("body", {})
                event_name = header.get("eventName") or body.get("eventName")

                if event_name == "PlayerMessage":
                    text = body.get("message") or body.get("properties", {}).get("Message", "")
                    text = text.strip()
                    if text.startswith("!code "):
                        raw_code = text[6:].strip()
                        asyncio.create_task(compile_and_deploy(raw_code, trigger_ota=True))
            except Exception as e:
                print(f"[MC ERROR] {e}")

    print("[MC] Minecraft ตัดการเชื่อมต่อแล้ว")
    mc_ws = None
    return ws


# Endpoint สำหรับ ESP32 เชื่อมเข้ามา (/esp32)
async def handle_esp32(request):
    global esp_ws, public_host
    public_host = request.host
    ws = web.WebSocketResponse()
    await ws.prepare(request)
    esp_ws = ws
    print(f"[ESP32] บอร์ดเชื่อมต่อแล้ว (Host: {public_host})")

    async for msg in ws:
        if msg.type == web.WSMsgType.TEXT:
            try:
                data = json.loads(msg.data)
                mtype = data.get("type")
                if mtype == "hello":
                    if data.get("safeMode"):
                        await mc_chat("ESP32 ออนไลน์ในโหมด SAFE MODE (พร้อมรับโค้ดใหม่)")
                    else:
                        await mc_status("ESP32 ออนไลน์พร้อมใช้งาน!")
                        await mc_chat("ESP32 รันโค้ดใหม่และเชื่อมต่อกลับสำเร็จ!")
                elif mtype == "log":
                    await mc_chat(f"[ESP32] {data.get('msg', '')}")
            except Exception as e:
                print(f"[ESP32 ERROR] {e}")

    print("[ESP32] บอร์ดหลุดการเชื่อมต่อ")
    esp_ws = None
    return ws


# Endpoint เสิร์ฟไฟล์ .bin ให้ ESP32 โหลดไป OTA
async def handle_firmware(request):
    if not BIN_FILE.exists():
        return web.Response(status=404, text="ยังไม่มีไฟล์ firmware.bin")
    return web.FileResponse(BIN_FILE)


# Endpoint ไว้ทดสอบคอมไพล์จาก Terminal ในเฟส 1
async def handle_test_compile(request):
    raw_code = await request.text()
    ok, info = await compile_and_deploy(raw_code, trigger_ota=False)
    status = 200 if ok else 400
    return web.Response(status=status, text=f"{'OK' if ok else 'ERROR'}: {info}\n")


app = web.Application()
app.add_routes([
    web.get("/", handle_root),
    web.get("/esp32", handle_esp32),
    web.get("/firmware.bin", handle_firmware),
    web.post("/test_compile", handle_test_compile),
])

if __name__ == "__main__":
    web.run_app(app, host="0.0.0.0", port=8080)
