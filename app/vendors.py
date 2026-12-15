"""RTSP presets for popular camera / NVR brands. Any other model works via the 'generic' preset
with a custom RTSP path (every ONVIF/RTSP camera is supported)."""

VENDORS = {
    "generic": {"name": "Другая модель (RTSP)", "path": "/", "rtsp": 554, "http": 80},
    "hikvision": {"name": "Hikvision / HiWatch / EZVIZ", "path": "/Streaming/Channels/102", "rtsp": 554, "http": 80},
    "dahua": {"name": "Dahua / Imou / Amcrest", "path": "/cam/realmonitor?channel=1&subtype=1", "rtsp": 554, "http": 80},
    "uniview": {"name": "Uniview (UNV)", "path": "/unicast/c1/s1/live", "rtsp": 554, "http": 80},
    "tplink": {"name": "TP-Link Tapo / VIGI", "path": "/stream2", "rtsp": 554, "http": 80},
    "reolink": {"name": "Reolink", "path": "/h264Preview_01_sub", "rtsp": 554, "http": 80},
    "axis": {"name": "Axis", "path": "/axis-media/media.amp", "rtsp": 554, "http": 80},
    "tiandy": {"name": "Tiandy", "path": "/1/1", "rtsp": 554, "http": 80},
    "trassir": {"name": "Trassir / ActiveCam", "path": "/live/sub", "rtsp": 554, "http": 80},
    "milesight": {"name": "Milesight", "path": "/main", "rtsp": 554, "http": 80},
}

# Patterns of failed logins / attacks seen in camera, NVR and router logs (syslog or HTTP push)
FAIL_PATTERNS = [
    r"login\s*fail", r"log\s*in\s*fail", r"authenticat\w*\s*fail", r"invalid\s*(user|password|login)",
    r"illegal\s*(login|access)", r"password\s*(error|wrong|incorrect)", r"wrong\s*password",
    r"unauthori[sz]ed", r"user\s*locked", r"account\s*locked", r"brute", r"failed\s*password",
    r"Неверный пароль", r"ошибка входа",
]
ALARM_TYPES = {
    "illegalaccess": ("Незаконный доступ к камере", "critical"),
    "illegallogin": ("Попытка взлома (неверный логин)", "critical"),
    "badrequest": ("Подозрительный запрос к камере", "warning"),
    "tamperdetection": ("Камеру закрыли / сдвинули", "critical"),
    "shelteralarm": ("Камеру закрыли / сдвинули", "critical"),
    "videoloss": ("Потеря видеосигнала", "critical"),
    "videotampering": ("Камеру закрыли / сдвинули", "critical"),
    "ipconflict": ("Конфликт IP-адресов", "warning"),
    "diskerror": ("Ошибка диска NVR", "critical"),
    "diskfull": ("Диск NVR заполнен", "warning"),
    "nethddi": ("Сеть отключена (NVR)", "warning"),
    "loginlocked": ("Аккаунт камеры заблокирован после подбора пароля", "critical"),
}
