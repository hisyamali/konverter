"""Registry job konversi yang hidup selama proses server.

Streamlit mengeksekusi ulang skrip aplikasi pada setiap rerun, sehingga variabel
global di ``streamlit_app.py`` akan di-reset. Modul ini di-cache oleh ``sys.modules``
sehingga dict di bawah tetap sama selama proses server berjalan.
"""

import threading

JOBS = {}
LOCK = threading.Lock()