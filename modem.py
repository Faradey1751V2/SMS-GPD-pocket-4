import serial
import time
import threading
import queue
import json
import re
import quopri
from pathlib import Path
from datetime import datetime
import customtkinter as ctk
from tkinter import filedialog, messagebox

# --- НАСТРОЙКИ ---
PORT = 'COM4'
BAUD = 115200
CONTACTS_FILE = Path(__file__).parent / 'contacts.json'
HISTORY_FILE = Path(__file__).parent / 'sms_history.jsonl'
DEBUG_FILE = Path(__file__).parent / 'modem_debug.log'
SELF_FILE = Path(__file__).parent / 'self_number.txt'
DEFAULT_VCF = r'C:\Users\GPD Pocket 4\Documents\vcards_20261130_232841.vcf'
DEBUG_RX = False   # True - писать весь трафик модема в лог (для отладки)

# --- ОБЩЕЕ СОСТОЯНИЕ ---
buffer = ''
buffer_lock = threading.Lock()
incoming_queue = []      # уведомления +CMTI (SMS в памяти)
cmt_queue = []           # прямые доставки +CMT (заголовок, текст)
queue_lock = threading.Lock()
modem_busy = threading.Lock()
SELF_NUMBER = None
deleted_idx = set()
deleted_lock = threading.Lock()

# --- УТИЛИТЫ UCS2 ---

def hex_to_text(h):
    try:
        return bytes.fromhex(h).decode('utf-16-be', errors='replace')
    except Exception:
        return h

def text_to_hex(t):
    return t.encode('utf-16-be').hex().upper()

def is_hex(s):
    return bool(re.fullmatch(r'(?:[0-9A-Fa-f]{4})+', s or ''))

def normalize_number(raw):
    raw = raw.strip().replace(' ', '').replace('-', '').replace('(', '').replace(')', '')
    if raw.startswith('8') and len(raw) == 11 and raw[1:].isdigit():
        raw = '+7' + raw[1:]
    return raw

def canon_number(num):
    n = normalize_number(num)
    if not n.startswith('+'):
        n = '+' + n
    return n

def get_name(number):
    c = canon_number(number)
    if not re.fullmatch(r'\+\d{5,}', c):
        return 'Неизвестный'
    if SELF_NUMBER and c == SELF_NUMBER:
        return 'Я (этот модем)'
    for x in load_contacts():
        if canon_number(x['number']) == c:
            return x['name']
    return c

# --- СОБСТВЕННЫЙ НОМЕР ---

def load_self_number():
    try:
        num = canon_number(SELF_FILE.read_text(encoding='utf-8').strip())
        if re.fullmatch(r'\+\d{5,}', num):
            return num
    except Exception:
        pass
    return None

def save_self_number(num):
    SELF_FILE.write_text(canon_number(num) + '\n', encoding='utf-8')

# --- ОТЛАДКА ---

def debug_log(tag, data):
    try:
        with DEBUG_FILE.open('a', encoding='utf-8') as f:
            f.write(f'[{datetime.now().strftime("%Y-%m-%d %H:%M:%S")}] {tag}: {data!r}\n')
    except Exception:
        pass

# --- ЯДРО ПОРТА ---

def harvest_locked():
    """Вызывается ТОЛЬКО под buffer_lock: уводит +CMTI и +CMT в очереди."""
    while True:
        m1 = re.search(r'\+CMTI:[^\r\n]*\r\n', buffer)
        m2 = re.search(r'\+CMT:[^\r\n]*\r\n[^\r\n]*', buffer)
        if not m1 and not m2:
            break
        if m1 and (not m2 or m1.start() < m2.start()):
            with queue_lock:
                incoming_queue.append(m1.group(0).strip())
            globals()['buffer'] = buffer.replace(m1.group(0), '', 1)
        else:
            chunk = m2.group(0)
            hdr, _, payload = chunk.partition('\r\n')
            with queue_lock:
                cmt_queue.append((hdr.strip(), payload.strip()))
            globals()['buffer'] = buffer.replace(chunk, '', 1)

def clear_buffer():
    with buffer_lock:
        harvest_locked()
        globals()['buffer'] = ''

def wait_for(tokens, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        with buffer_lock:
            harvest_locked()
            for t in tokens:
                pos = buffer.find(t)
                if pos != -1:
                    out = buffer[:pos + len(t)]
                    globals()['buffer'] = buffer[pos + len(t):]
                    return out
        time.sleep(0.05)
    with buffer_lock:
        harvest_locked()
        out, globals()['buffer'] = buffer, ''
    return out

def send_at(ser, cmd, timeout=3.0):
    clear_buffer()
    ser.write((cmd + '\r').encode('ascii'))
    return wait_for(['OK', 'ERROR'], timeout)

def rx_loop(ser):
    while True:
        try:
            data = ser.read(ser.in_waiting or 1)
            if not data:
                continue
            chunk = data.decode('ascii', errors='ignore')
            if DEBUG_RX:
                debug_log('RX', chunk)
            with buffer_lock:
                globals()['buffer'] += chunk
                harvest_locked()
        except serial.SerialException:
            break
        except Exception:
            time.sleep(0.1)

# --- ИСТОРИЯ ---

def log_sms(direction, number, text):
    rec = {
        'time': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'dir': direction,
        'number': canon_number(number),
        'text': text,
    }
    with HISTORY_FILE.open('a', encoding='utf-8') as f:
        f.write(json.dumps(rec, ensure_ascii=False) + '\n')

def load_history():
    try:
        return [json.loads(line) for line in
                HISTORY_FILE.read_text(encoding='utf-8').splitlines() if line.strip()]
    except Exception:
        return []

# --- ПРОЧЁС ПАМЯТИ ---

def scan_all(ser, gui_queue):
    """Прочитать и забрать ВСЕ SMS из памяти модема. Возвращает число забранных."""
    found = 0
    with modem_busy:
        resp = send_at(ser, 'AT+CMGL="ALL"', timeout=5)
        if '+CMGL:' not in resp and 'ERROR' in resp:
            # на случай, если на UCS2 нужен hex-параметр
            resp = send_at(ser, 'AT+CMGL="0041004C004C"', timeout=5)
    if '+CMGL:' not in resp:
        if 'ERROR' in resp:
            debug_log('CMGL_ERR', resp.strip()[:200])
        return 0
    lines = resp.splitlines()
    for i, l in enumerate(lines):
        m = re.match(r'\+CMGL:\s*(\d+)', l)
        if not m:
            continue
        idx = int(m.group(1))
        with deleted_lock:
            if idx in deleted_idx:
                continue
            deleted_idx.add(idx)
        mm = re.search(r'"([^"]*)","([^"]*)"', l)
        sender = mm.group(2) if mm else ''
        body = next((lines[j].strip() for j in range(i + 1, len(lines))
                     if lines[j].strip()
                     and not lines[j].startswith('+CMGL')
                     and not lines[j].startswith('OK')), '')
        if is_hex(sender):
            sender = hex_to_text(sender)
        if is_hex(body):
            body = hex_to_text(body)
        sender = canon_number(sender)
        if sender:
            log_sms('in', sender, body)
            gui_queue.put(('incoming', sender, body))
            found += 1
        with modem_busy:
            send_at(ser, f'AT+CMGD={idx}', timeout=2)
    return found

# --- ВХОДЯЩИЕ ---

def deliver(ser, gui_queue, sender, body):
    sender = canon_number(sender)
    if not sender:
        debug_log('NO_SENDER', f'{sender!r} / {body!r}')
        return
    log_sms('in', sender, body)
    gui_queue.put(('incoming', sender, body))

def handle_incoming(ser, gui_queue):
    while True:
        item = None
        with queue_lock:
            if cmt_queue:
                item = ('cmt',) + cmt_queue.pop(0)
            elif incoming_queue:
                item = ('cmti', incoming_queue.pop(0))
        if not item:
            time.sleep(0.2)
            continue

        try:
            # --- прямой канал +CMT: номер и текст уже в уведомлении ---
            if item[0] == 'cmt':
                hdr, payload = item[1], item[2]
                debug_log('CMT', f'{hdr} | {payload}')
                mm = re.search(r'"([^"]*)"', hdr)
                sender = mm.group(1) if mm else ''
                body = payload.strip()
                if is_hex(sender):
                    sender = hex_to_text(sender)
                if is_hex(body):
                    body = hex_to_text(body)
                deliver(ser, gui_queue, sender, body)
                continue

            # --- путь +CMTI: SMS лежит в памяти ---
            line = item[1]
            debug_log('CMTI', line)
            try:
                idx = int(re.search(r'(\d+)\s*$', line).group(1))
            except Exception:
                debug_log('CMTI_RAW', line)
                continue

            with deleted_lock:
                if idx in deleted_idx:
                    continue

            with modem_busy:
                resp = send_at(ser, f'AT+CMGR={idx}', timeout=3)

            if '+CMGR:' not in resp:
                # фантом/пустая ячейка: модем мог ещё не дописать сообщение
                # в память — ждём и прочёсываем, при пустом результате
                # повторяем через 8 секунд
                time.sleep(1.5)
                if scan_all(ser, gui_queue) == 0:
                    time.sleep(8)
                    scan_all(ser, gui_queue)
                continue

            sender, body = '', ''
            lines = resp.splitlines()
            for i, l in enumerate(lines):
                if l.startswith('+CMGR:'):
                    mm = re.search(r'"([^"]*)","([^"]*)"', l)
                    sender = mm.group(2) if mm else ''
                    body = next((x.strip() for x in lines[i+1:]
                                 if x.strip() and not x.startswith('OK')), '')
                    break

            if is_hex(sender):
                sender = hex_to_text(sender)
            if is_hex(body):
                body = hex_to_text(body)
            sender = canon_number(sender)

            if not sender:
                debug_log('CMGR_EMPTY_SENDER', resp)
                continue

            with deleted_lock:
                deleted_idx.add(idx)

            deliver(ser, gui_queue, sender, body)

            with modem_busy:
                send_at(ser, f'AT+CMGD={idx}', timeout=2)
        except Exception as e:
            debug_log('INCOMING_ERROR', str(e))

def sweep_unread(ser, gui_queue):
    """Страховка: раз в 20 сек прочёсываем память модема."""
    while True:
        time.sleep(20)
        try:
            scan_all(ser, gui_queue)
        except Exception as e:
            debug_log('SWEEP_ERROR', str(e))

# --- ОТПРАВКА ---

def send_sms(ser, number, text):
    number = canon_number(number)
    eff = 70 - 8
    parts = [text[i:i+eff] for i in range(0, len(text), eff)]
    total = len(parts)
    errors = []

    with modem_busy:
        send_at(ser, 'AT+CSCS="UCS2"', timeout=2)
        send_at(ser, 'AT+CSMP=17,167,0,8', timeout=2)

        for i, part in enumerate(parts, 1):
            label = f'({i}/{total}) ' if total > 1 else ''
            clear_buffer()
            ser.write(f'AT+CMGS="{text_to_hex(number)}"\r'.encode('ascii'))
            r = wait_for(['>', 'ERROR'], 8)
            if '>' not in r:
                errors.append(f'часть {i}: {r.strip()[-80:]}')
                ser.write(b'\x1b')
                time.sleep(0.3)
                continue
            time.sleep(0.2)
            ser.write(text_to_hex(label + part).encode('ascii') + b'\x1A')
            r = wait_for(['+CMGS:', 'ERROR'], 15)
            if '+CMGS:' not in r:
                errors.append(f'часть {i}: {r.strip()[-80:]}')

    if not errors:
        log_sms('out', number, text)
        return 'SMS отправлено' + (' (частями)' if total > 1 else '')
    return 'Ошибка отправки: ' + '; '.join(errors)

# --- ДИАГНОСТИКА ---

def run_diagnostics(ser, push):
    res = []
    with modem_busy:
        r = send_at(ser, 'AT', timeout=3)
        res.append(('Модем', 'отвечает' if 'OK' in r else 'НЕ ОТВЕЧАЕТ', 'OK' in r))

        r = send_at(ser, 'AT+CPIN?', timeout=3)
        m = re.search(r'CPIN:\s*([A-Za-z]+)', r)
        pin = (m.group(1) if m else '?')
        res.append(('SIM-карта', pin, pin.upper() == 'READY'))

        r = send_at(ser, 'AT+CSQ', timeout=3)
        m = re.search(r'CSQ:\s*(\d+)', r)
        val = int(m.group(1)) if m else 99
        if val in (0, 99):
            res.append(('Сигнал', 'нет сигнала', False))
        else:
            dbm = val * 2 - 113
            res.append(('Сигнал', f'{dbm} dBm', dbm > -110))

        r = send_at(ser, 'AT+COPS?', timeout=10)
        m = re.search(r'COPS:\s*\d+(?:,\s*(\d+),\s*"([^"]*)")?', r)
        if m and m.group(2):
            name = m.group(2)
            if is_hex(name):
                name = hex_to_text(name)
            res.append(('Оператор', name, True))
        else:
            res.append(('Оператор', '—', False))

        state = None
        r = send_at(ser, 'AT+CREG?', timeout=5)
        m = re.search(r'CREG:\s*\d+\s*,\s*(\d+)', r)
        if m:
            state = m.group(1)
        if state in (None, '0'):
            r = send_at(ser, 'AT+CEREG?', timeout=5)
            m = re.search(r'CEREG:\s*\d+\s*,\s*(\d+)', r)
            if m:
                state = m.group(1)
        reg_map = {
            '0': ('нет регистрации', False),
            '1': ('домашняя сеть', True),
            '2': ('поиск сети...', False),
            '3': ('отказ сети', False),
            '5': ('роуминг', True),
        }
        txt, ok = reg_map.get(state or '?', (str(state), False))
        res.append(('Регистрация', txt, ok))

        r = send_at(ser, 'AT+CGATT?', timeout=5)
        m = re.search(r'CGATT:\s*(\d)', r)
        att = (m.group(1) if m else '0')
        res.append(('GPRS/LTE', 'подключён' if att == '1' else 'не подключён', att == '1'))

        if att == '1':
            r = send_at(ser, 'AT+CGACT?', timeout=5)
            m = re.search(r'CGACT:\s*\d+\s*,\s*(\d)', r)
            act = (m.group(1) if m else '0')
            res.append(('PDP-контекст', 'активен' if act == '1' else 'не активен', act == '1'))
            if act == '1':
                r = send_at(ser, 'AT+CGPADDR', timeout=5)
                m = re.search(r'CGPADDR:\s*\d+\s*,\s*"([\d.]+)"', r)
                if m:
                    res.append(('IP-адрес', m.group(1), True))

        # голосовые вызовы: проверяем, что модем принимает команды управления звонками
        r = send_at(ser, 'AT+CLCC', timeout=3)
        calls_ok = 'OK' in r and 'ERROR' not in r
        res.append(('Звонки', 'поддерживаются' if calls_ok else 'не поддерживаются', calls_ok))

    push(('status', res))

# --- КОНТАКТЫ ---

def load_contacts():
    try:
        return json.loads(CONTACTS_FILE.read_text(encoding='utf-8'))
    except Exception:
        return []

def save_contacts(contacts):
    CONTACTS_FILE.write_text(json.dumps(contacts, ensure_ascii=False, indent=2), encoding='utf-8')

def add_contact(name, number):
    contacts = [c for c in load_contacts() if canon_number(c['number']) != canon_number(number)]
    contacts.append({'name': name, 'number': canon_number(number)})
    save_contacts(contacts)

def decode_qp(s):
    try:
        return quopri.decodestring(s.encode('ascii')).decode('utf-8', errors='replace')
    except Exception:
        return s

def parse_vcf(path):
    if not Path(path).exists():
        return []
    raw = Path(path).read_text(encoding='utf-8', errors='ignore')
    raw = re.sub(r'=\r?\n', '', raw)
    contacts = []
    for card in raw.split('BEGIN:VCARD')[1:]:
        name, number = '', ''
        fn = re.search(r'FN[^:]*:(.+)', card)
        if fn:
            name = decode_qp(fn.group(1).strip())
        tel = re.search(r'TEL[^:]*:([+\d\s\-]+)', card)
        if tel:
            number = re.sub(r'[^\d+]', '', tel.group(1))
        if number:
            contacts.append((name or 'Без имени', number))
    return contacts

# --- GUI ---

class App(ctk.CTk):
    def __init__(self, ser):
        super().__init__()
        self.ser = ser
        self.title('Pocket SMS')
        self.geometry('1000x640')
        ctk.set_appearance_mode('dark')
        ctk.set_default_color_theme('blue')

        self.gui_queue = queue.Queue()
        self.current_chat = None

        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(0, weight=1)

        # ------- ЛЕВАЯ ПАНЕЛЬ -------
        left = ctk.CTkFrame(self, width=320)
        left.grid(row=0, column=0, sticky='nsw', padx=8, pady=8)
        left.grid_propagate(False)
        left.grid_columnconfigure(0, weight=1)
        left.grid_rowconfigure(4, weight=1)

        ctk.CTkLabel(left, text='Статус модема', font=('', 15, 'bold')).grid(
            row=0, column=0, sticky='w', padx=10, pady=(10, 2))

        self.status_box = ctk.CTkFrame(left)
        self.status_box.grid(row=1, column=0, sticky='ew', padx=10)
        self.status_box.grid_columnconfigure(1, weight=1)

        ctk.CTkButton(left, text='Обновить статус', command=self.refresh_status,
                      height=28).grid(row=2, column=0, sticky='ew', padx=10, pady=6)

        ctk.CTkButton(left, text='Мой номер', command=self.edit_self_number,
                      height=28, fg_color='transparent',
                      border_width=1).grid(row=3, column=0, sticky='ew', padx=10, pady=(0, 6))

        ctk.CTkLabel(left, text='Чаты', font=('', 15, 'bold')).grid(
            row=4, column=0, sticky='sw', padx=10, pady=(0, 2))
        self.chat_list = ctk.CTkScrollableFrame(left, fg_color='transparent')
        self.chat_list.grid(row=5, column=0, sticky='nsew', padx=6, pady=(0, 4))

        btns = ctk.CTkFrame(left, fg_color='transparent')
        btns.grid(row=6, column=0, sticky='ew', padx=10, pady=(0, 10))
        btns.grid_columnconfigure(0, weight=1)
        btns.grid_columnconfigure(1, weight=1)
        ctk.CTkButton(btns, text='+ контакт', height=28,
                      command=self.add_contact_dialog).grid(row=0, column=0, sticky='ew', padx=(0, 3))
        ctk.CTkButton(btns, text='Импорт VCF', height=28,
                      command=self.import_vcf).grid(row=0, column=1, sticky='ew', padx=(3, 0))

        # ------- ПРАВАЯ ПАНЕЛЬ -------
        right = ctk.CTkFrame(self)
        right.grid(row=0, column=1, sticky='nsew', padx=(0, 8), pady=8)
        right.grid_rowconfigure(1, weight=1)
        right.grid_columnconfigure(0, weight=1)

        chead = ctk.CTkFrame(right, fg_color='transparent')
        chead.grid(row=0, column=0, sticky='ew', padx=10, pady=(10, 4))
        chead.grid_columnconfigure(1, weight=1)
        self.btn_back = ctk.CTkButton(chead, text='←', width=40, command=self.back_to_chats)
        self.btn_back.grid(row=0, column=0)
        self.chat_title = ctk.CTkLabel(chead, text='', font=('', 18, 'bold'))
        self.chat_title.grid(row=0, column=1, sticky='w', padx=10)
        self.chat_number = ctk.CTkLabel(chead, text='', text_color='#999')
        self.chat_number.grid(row=0, column=2, sticky='e', padx=(0, 10))
        ctk.CTkButton(chead, text='＋ Новое SMS', width=130,
                      command=self.new_message).grid(row=0, column=3, sticky='e')

        self.msgbox = ctk.CTkTextbox(right, wrap='word')
        self.msgbox.grid(row=1, column=0, sticky='nsew', padx=10)
        self.msgbox.configure(state='disabled')
        try:
            self.msgbox.tag_config('out', foreground='#7ec9ff')
            self.msgbox.tag_config('in', foreground='#e8e8e8')
        except Exception:
            try:
                self.msgbox._textbox.tag_config('out', foreground='#7ec9ff')
                self.msgbox._textbox.tag_config('in', foreground='#e8e8e8')
            except Exception:
                pass

        send_row = ctk.CTkFrame(right, fg_color='transparent')
        send_row.grid(row=2, column=0, sticky='ew', padx=10, pady=8)
        send_row.grid_columnconfigure(0, weight=1)
        self.chat_entry = ctk.CTkEntry(send_row, placeholder_text='Сообщение...')
        self.chat_entry.grid(row=0, column=0, sticky='ew')
        self.chat_entry.bind('<Return>', self.send_current)
        ctk.CTkButton(send_row, text='Отправить', width=110,
                      command=self.send_current).grid(row=0, column=1, padx=(8, 0))

        self.welcome = ctk.CTkLabel(right, text='Выбери чат слева\nили нажми «Новое SMS»',
                                    font=('', 16), text_color='#666')
        self.welcome.grid(row=1, column=0)
        self.msgbox.grid_remove()
        send_row.grid_remove()
        self.btn_back.grid_remove()

        threading.Thread(target=rx_loop, args=(self.ser,), daemon=True).start()
        threading.Thread(target=handle_incoming, args=(self.ser, self.gui_queue), daemon=True).start()
        threading.Thread(target=sweep_unread, args=(self.ser, self.gui_queue), daemon=True).start()
        self.render_chats()

        # если номера ещё нет в файле — спрашиваем при запуске,
        # и только потом инициализируем модем
        if not load_self_number():
            self.ask_self_number_at_startup()

        threading.Thread(target=init_modem, args=(self.ser, self.gui_queue), daemon=True).start()

        self.protocol('WM_DELETE_WINDOW', self.on_close)
        self.poll()

    def on_close(self):
        try:
            self.ser.close()
        except Exception:
            pass
        self.destroy()

    def refresh_status(self):
        threading.Thread(target=run_diagnostics,
                         args=(self.ser, self.gui_queue.put), daemon=True).start()

    def poll(self):
        try:
            while True:
                item = self.gui_queue.get_nowait()
                self.handle_event(item)
        except queue.Empty:
            pass
        self.after(200, self.poll)

    def handle_event(self, item):
        kind = item[0]
        if kind == 'status':
            self.render_status(item[1])
        elif kind == 'incoming':
            number, text = item[1], item[2]
            self.render_chats()
            if self.current_chat == number:
                self.render_chat()
        elif kind == 'send_done':
            self.render_chats()
            if self.current_chat == item[1]:
                self.render_chat()
        elif kind == 'error':
            debug_log('GUI_ERROR', item[1])
            print(item[1])

    def render_status(self, res):
        for w in self.status_box.winfo_children():
            w.destroy()
        for i, (name, value, ok) in enumerate(res):
            color = '#7dd87d' if ok else '#ff7a7a'
            ctk.CTkLabel(self.status_box, text=name, anchor='w').grid(
                row=i, column=0, sticky='w', padx=(8, 4), pady=1)
            ctk.CTkLabel(self.status_box, text=value, text_color=color, anchor='e').grid(
                row=i, column=1, sticky='e', padx=(4, 8), pady=1)

    # --- мой номер ---

    def ask_self_number_at_startup(self):
        win = ctk.CTkToplevel(self)
        win.title('Настройка: мой номер')
        win.geometry('420x250')
        win.attributes('-topmost', True)
        win.grab_set()

        ctk.CTkLabel(win,
                     text='Номер SIM-карты этого модема.\n'
                          'Он нужен, чтобы помечать чат с самим собой\n'
                          'и хранится в self_number.txt рядом с программой.',
                     font=('', 13), justify='left').pack(anchor='w', padx=20, pady=(16, 6))
        entry = ctk.CTkEntry(win, placeholder_text='+79131234567', width=300)
        entry.pack(padx=20)
        entry.focus()

        def do_save():
            num = normalize_number(entry.get().strip())
            if not re.fullmatch(r'\+\d{5,}', num):
                messagebox.showwarning('Мой номер', 'Не похоже на номер. Пример: +79131234567')
                return
            save_self_number(num)
            global SELF_NUMBER
            SELF_NUMBER = num
            win.destroy()

        def do_skip():
            win.destroy()

        ctk.CTkButton(win, text='Сохранить', command=do_save).pack(
            padx=20, pady=(12, 4), fill='x')
        ctk.CTkButton(win, text='Пропустить — задам позже через «Мой номер»',
                      command=do_skip, fg_color='transparent', border_width=1,
                      text_color='#aaa').pack(padx=20, pady=(0, 16), fill='x')
        entry.bind('<Return>', lambda e: do_save())

        self.wait_window(win)   # держим ход программы, пока окно не закрыто

    def edit_self_number(self):
        win = ctk.CTkToplevel(self)
        win.title('Мой номер')
        win.geometry('340x220')
        win.attributes('-topmost', True)

        ctk.CTkLabel(win, text='Номер этого модема (SIM-карты):',
                     font=('', 13, 'bold')).pack(anchor='w', padx=20, pady=(16, 4))
        entry = ctk.CTkEntry(win, placeholder_text='+7913...', width=280)
        entry.pack(padx=20)
        entry.insert(0, load_self_number() or '')
        entry.focus()

        def save():
            num = normalize_number(entry.get().strip())
            if not re.fullmatch(r'\+\d{5,}', num):
                messagebox.showwarning('Мой номер', 'Не похоже на номер. Пример: +79131234567')
                return
            save_self_number(num)
            global SELF_NUMBER
            SELF_NUMBER = num
            win.destroy()
            self.render_chats()   # чтобы «Я (этот модем)» сразу подписался
        ctk.CTkButton(win, text='Сохранить', command=save).pack(padx=20, pady=(10, 0), fill='x')
        entry.bind('<Return>', lambda e: save())

    # --- чаты ---

    def render_chats(self):
        for w in self.chat_list.winfo_children():
            w.destroy()
        history = [m for m in load_history() if m['text']]
        dialogs = {}
        for m in history:
            dialogs[m['number']] = m['time']
        order = sorted(dialogs.items(), key=lambda x: x[1], reverse=True)
        if not order:
            ctk.CTkLabel(self.chat_list, text='Пока пусто.\nНачни переписку!',
                         text_color='#888').pack(pady=20)
            return
        for num, last_time in order:
            last_msg = next((m['text'] for m in reversed(history) if m['number'] == num), '')
            preview = (last_msg[:38] + '…') if len(last_msg) > 38 else last_msg
            frame = ctk.CTkFrame(self.chat_list, cursor='hand2')
            frame.pack(fill='x', pady=2)
            l1 = ctk.CTkLabel(frame, text=get_name(num), font=('', 14, 'bold'), anchor='w')
            l1.pack(fill='x', padx=10, pady=(6, 0))
            l2 = ctk.CTkLabel(frame, text=f'{last_time[11:16]}  {preview}',
                              text_color='#999', anchor='w', justify='left')
            l2.pack(fill='x', padx=10, pady=(0, 6))
            frame.bind('<Button-1>', lambda e, n=num: self.open_chat(n))
            l1.bind('<Button-1>', lambda e, n=num: self.open_chat(n))
            l2.bind('<Button-1>', lambda e, n=num: self.open_chat(n))

    def open_chat(self, number):
        self.current_chat = canon_number(number)
        debug_log('OPEN_CHAT', f'raw={number!r} canon={self.current_chat!r} '
                               f'SELF={SELF_NUMBER!r} name={get_name(self.current_chat)!r}')
        self.chat_title.configure(text=get_name(self.current_chat))
        self.chat_number.configure(text=self.current_chat)
        self.welcome.grid_remove()
        self.msgbox.grid()
        self.chat_entry.master.grid()
        self.btn_back.grid()
        self.render_chat()
        self.chat_entry.focus()

    def back_to_chats(self):
        self.current_chat = None
        self.msgbox.grid_remove()
        self.chat_entry.master.grid_remove()
        self.btn_back.grid_remove()
        self.chat_title.configure(text='')
        self.chat_number.configure(text='')
        self.welcome.grid()
        self.render_chats()

    def render_chat(self):
        self.msgbox.configure(state='normal')
        self.msgbox.delete('1.0', 'end')
        for m in [x for x in load_history()
                  if x['number'] == self.current_chat and x['text']]:
            ts = m['time'][11:16]
            if m['dir'] == 'out':
                self.msgbox.insert('end', f'[{ts}] ТЫ: {m["text"]}\n', 'out')
            else:
                self.msgbox.insert('end', f'[{ts}] {get_name(m["number"])}: {m["text"]}\n', 'in')
        self.msgbox.configure(state='disabled')
        try:
            self.msgbox.see('end')
        except Exception:
            pass

    def send_current(self, event=None):
        text = self.chat_entry.get().strip()
        if not text or not self.current_chat:
            return
        self.chat_entry.delete(0, 'end')

        def worker():
            result = send_sms(self.ser, self.current_chat, text)
            self.gui_queue.put(('send_done', self.current_chat, result))
        threading.Thread(target=worker, daemon=True).start()

    # --- новое SMS ---

    def new_message(self):
        win = ctk.CTkToplevel(self)
        win.title('Новое SMS')
        win.geometry('440x560')
        win.attributes('-topmost', True)

        ctk.CTkLabel(win, text='Кому (имя или номер):', font=('', 14, 'bold')).pack(
            anchor='w', padx=20, pady=(16, 4))
        entry = ctk.CTkEntry(win, placeholder_text='Например: Арина или +7913...')
        entry.pack(fill='x', padx=20)

        ctk.CTkButton(win, text='Отправить на этот номер/имя', height=30,
                      command=lambda: self.resolve_recipient(win, entry.get().strip())
                      ).pack(fill='x', padx=20, pady=(6, 0))
        entry.bind('<Return>', lambda e: self.resolve_recipient(win, entry.get().strip()))

        ctk.CTkLabel(win, text='Или выбери из контактов:', font=('', 13, 'bold'),
                     text_color='#999').pack(anchor='w', padx=20, pady=(12, 2))

        list_frame = ctk.CTkScrollableFrame(win)
        list_frame.pack(fill='both', expand=True, padx=20, pady=(0, 16))

        def fill_list(q=''):
            for w in list_frame.winfo_children():
                w.destroy()
            try:
                contacts = load_contacts()
            except Exception as e:
                debug_log('FILL_LIST_LOAD_ERR', str(e))
                contacts = []
            if not isinstance(contacts, list):
                debug_log('FILL_LIST_BAD_TYPE', repr(type(contacts)))
                contacts = []

            qq = (q or '').lower().strip()
            shown = 0
            for c in contacts:
                if not isinstance(c, dict):
                    continue
                name = str(c.get('name', '') or '')
                raw_num = str(c.get('number', '') or '')
                if not raw_num:
                    continue
                if qq and qq not in name.lower() and qq not in raw_num.lower():
                    continue
                shown += 1
                n = canon_number(raw_num)
                row = ctk.CTkFrame(list_frame)
                row.pack(fill='x', pady=2)
                info = ctk.CTkFrame(row, fg_color='transparent')
                info.pack(side='left', fill='both', expand=True, padx=(10, 4), pady=6)
                ctk.CTkLabel(info, text=name or 'Без имени',
                             font=('', 13, 'bold'), anchor='w').pack(anchor='w')
                ctk.CTkLabel(info, text=raw_num, text_color='#999', anchor='w').pack(anchor='w')
                # номер зафиксирован в замыкании через аргумент по умолчанию
                ctk.CTkButton(row, text='Выбрать', width=90, height=26,
                              command=lambda nn=n: self.resolve_recipient(win, nn)
                              ).pack(side='right', padx=(4, 10), pady=6)

            debug_log('FILL_LIST', f'q={q!r} contacts={len(contacts)} shown={shown}')
            if shown == 0:
                ctk.CTkLabel(list_frame, text='Ничего не найдено',
                             text_color='#888').pack(pady=20)

        fill_list()
        entry.bind('<KeyRelease>', lambda e: fill_list(entry.get()))

    def resolve_recipient(self, win, target):
        if not target:
            return
        found = [x for x in load_contacts() if x['name'].lower() == target.lower()]
        if len(found) == 1:
            number = canon_number(found[0]['number'])
        elif len(found) > 1:
            messagebox.showinfo('Новое SMS',
                                'Таких контактов несколько, уточни в поле — имя или номер.')
            return
        else:
            number = canon_number(target)
            if not re.fullmatch(r'\+\d{5,}', number):
                messagebox.showwarning('Новое SMS', 'Контакт не найден, и это не похоже на номер.')
                return
        win.destroy()
        # задержка, чтобы клик не «провалился» в главное окно под курсором
        self.after(200, lambda: self.open_chat(number))

    # --- контакты ---

    def add_contact_dialog(self):
        win = ctk.CTkToplevel(self)
        win.title('Новый контакт')
        win.geometry('300x170')
        win.attributes('-topmost', True)
        win.grab_set()
        e_name = ctk.CTkEntry(win, placeholder_text='Имя')
        e_name.pack(padx=20, pady=(20, 6), fill='x')
        e_num = ctk.CTkEntry(win, placeholder_text='Номер')
        e_num.pack(padx=20, pady=6, fill='x')

        def save():
            name, number = e_name.get().strip(), normalize_number(e_num.get().strip())
            if name and number:
                add_contact(name, number)
                win.destroy()
        ctk.CTkButton(win, text='Сохранить', command=save).pack(padx=20, pady=(10, 20), fill='x')

    def import_vcf(self):
        path = filedialog.askopenfilename(
            title='Выбери VCF',
            initialfile=DEFAULT_VCF,
            filetypes=[('vCard', '*.vcf'), ('Все файлы', '*.*')])
        if not path:
            return
        imported = parse_vcf(path)
        for name, number in imported:
            add_contact(name, number)
        self.render_chats()
        messagebox.showinfo('Импорт', f'Импортировано контактов: {len(imported)}')

# --- ИНИЦИАЛИЗАЦИЯ МОДЕМА ---

def init_modem(ser, gui_queue):
    global SELF_NUMBER
    with modem_busy:
        send_at(ser, 'AT')
        send_at(ser, 'ATE0')
        send_at(ser, 'AT+CMEE=2')
        send_at(ser, 'AT+CMGF=1')
        send_at(ser, 'AT+CSCS="UCS2"')
        send_at(ser, 'AT+CPMS="ME","ME","ME"')
        send_at(ser, 'AT+CNMI=2,1,0,2,0')
        r = send_at(ser, 'AT+CNUM', timeout=3)
        m = re.search(r'CNUM:\s*"[^"]*","([^"]*)"', r)
        if m:
            num = m.group(1)
            if is_hex(num):
                num = hex_to_text(num)
            SELF_NUMBER = canon_number(num)

    if not SELF_NUMBER:
        # в памяти SIM номера нет — берём из файла (его либо уже создали,
        # либо вписали в диалоге при запуске)
        SELF_NUMBER = load_self_number()
        if SELF_NUMBER:
            debug_log('SELF_NUM', f'из файла: {SELF_NUMBER}')
        else:
            debug_log('SELF_NUM', 'номер не задан — впиши его через «Мой номер»')

    try:
        scan_all(ser, gui_queue)
    except Exception as e:
        debug_log('INIT_SCAN_ERROR', str(e))
    run_diagnostics(ser, gui_queue.put)

# --- ЗАПУСК ---

def main():
    try:
        ser = serial.Serial(PORT, BAUD, timeout=1)
    except Exception as e:
        print(f'Не удалось открыть {PORT}: {e}')
        print('Проверь, что другая копия программы закрыта.')
        return
    app = App(ser)
    app.mainloop()

if __name__ == '__main__':
    main()
