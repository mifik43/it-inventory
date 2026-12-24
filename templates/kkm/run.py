import os
import socket
from app import create_app

app = create_app()

def get_192_lan_ip():
    try:
        hostname = socket.gethostname()
        all_ips = socket.gethostbyname_ex(hostname)[2]
        for ip in all_ips:
            if ip.startswith("192.168."):
                return ip
        for ip in all_ips:
            if not ip.startswith("127.") and not ip.startswith("172."):
                return ip
        for ip in all_ips:
            if not ip.startswith("127."):
                return ip
    except Exception:
        pass
    return "127.0.0.1"

if __name__ == "__main__":
    lan_ip = get_192_lan_ip()
    print("\n" + "="*60)
    print("🚀 ДАШБОРД УСПЕШНО ЗАПУЩЕН!")
    print(f"👉 Ссылка для ВАС:        http://127.0.0.1:8000")
    print(f"👉 Ссылка для КОЛЛЕГ:     http://{lan_ip}:8000")
    print("="*60 + "\n")
    
    # use_reloader=False гарантирует строго 1 процесс Python в памяти
    app.run(host="0.0.0.0", port=8000, debug=True, use_reloader=False)
