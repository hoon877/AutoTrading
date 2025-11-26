import sys
import time
import threading
import queue
from functools import partial
import datetime
import random

import pandas as pd
from PyQt5.QtWidgets import (QApplication, QMainWindow, QWidget, QVBoxLayout,
                             QLabel, QLineEdit, QPushButton, QHBoxLayout, QSpinBox,
                             QDoubleSpinBox, QMessageBox, QStatusBar, QListWidget)
from PyQt5.QtCore import QEventLoop, QTimer
from PyQt5.QAxContainer import QAxWidget

# -----------------------------
# Rate limiter
# -----------------------------
class RateLimiter:
    def __init__(self, max_calls: int, per_seconds: float):
        self.max_calls = max_calls
        self.per_seconds = per_seconds
        self.lock = threading.Lock()
        self.calls = []

    def allow(self):
        with self.lock:
            now = time.time()
            self.calls = [t for t in self.calls if now - t < self.per_seconds]
            if len(self.calls) < self.max_calls:
                self.calls.append(now)
                return True
            return False

    def wait_for_slot(self):
        while True:
            if self.allow():
                return
            time.sleep(0.02)


# -----------------------------
# Order worker
# -----------------------------
class OrderWorker(threading.Thread):
    def __init__(self, ocx: QAxWidget, order_q: queue.Queue, limiter: RateLimiter):
        super().__init__(daemon=True)
        self.ocx = ocx
        self.q = order_q
        self.limiter = limiter
        self.running = True

    def run(self):
        while self.running:
            try:
                order = self.q.get(timeout=0.5)
            except queue.Empty:
                continue
            if order is None:
                break
            self.limiter.wait_for_slot()
            try:
                # Prepare and sanitize parameters
                order_name = str(order.get("order_name", "ORDER"))
                screen = str(order.get("screen", "1000"))
                acc = str(order.get("acc", "") or "")
                order_type = int(order.get("order_type", 1))
                code = str(order.get("code"))
                qty = int(order.get("qty", 0))
                price = int(order.get("price", 0))
                hoga = str(order.get("hoga", "03"))

                sig = "SendOrder(QString, QString, QString, int, QString, int, int, QString, QString)"

                if self.ocx is None:
                    print("[OrderWorker] OCX is None - cannot send order")
                    ret = None
                else:
                    # Try expanded-args form first (most reliable)
                    try:
                        ret = self.ocx.dynamicCall(sig, order_name, screen, acc, order_type, code, qty, price, hoga, "")
                    except Exception as e_dyn:
                        # if COM raised, print details and try tuple-form fallback
                        print("[OrderWorker] dynamicCall exception (expanded):", e_dyn)
                        try:
                            # some PyQt variants accept signature + tuple
                            ret = self.ocx.dynamicCall(sig, (order_name, screen, acc, order_type, code, qty, price, hoga, ""))
                        except Exception as e_dyn2:
                            # final fallback: use a generic Call method if available (rare)
                            print("[OrderWorker] dynamicCall tuple fallback failed:", e_dyn2)
                            raise e_dyn2

                print(f"[OrderWorker] SendOrder ret={ret} code={code} type={order_type} qty={qty} price={price}")

            except Exception as e:
                # Dump traceback-like information for debugging (but keep program alive)
                print("[OrderWorker] Exception sending order:", e)
            time.sleep(0.01)

    def stop(self):
        self.running = False
        try:
            self.q.put_nowait(None)
        except:
            pass


# -----------------------------
# Auto Trader
# -----------------------------
class KiwoomAutoTrader(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Kiwoom Auto Trader - 실투 버전 (수정본)")
        self.setGeometry(200, 200, 900, 640)
        self.status = QStatusBar()
        self.setStatusBar(self.status)

        # 데이터
        self.daily_data_df: pd.DataFrame = pd.DataFrame(columns=['시간', '시가', '고가', '저가', '종가', '거래량'])
        self.current_price = {}  # code -> 현재가 (int)
        self.positions = {}      # code -> {"qty": int, "buy_price": int}
        self.monitor_list = []   # 순수 코드 목록

        # manual action timestamps to prevent immediate auto re-entry
        self.manual_action_ts = {}  # code -> timestamp
        self.manual_cooldown = 5.0  # seconds cooldown after manual action

        # 계좌
        self.account = None
        self.connected = False

        # 주문 큐
        self.order_q = queue.Queue()
        self.rate_limiter = RateLimiter(5, 1.0)
        self.order_worker = OrderWorker(None, self.order_q, self.rate_limiter)
        self.order_worker.start()

        # 전략 기본값
        self.allocation_pct = 10.0
        self.take_profit_pct = 5.0
        self.stop_loss_pct = 2.0

        # OCX
        self.login_event_loop = QEventLoop()
        self.kiwoom = QAxWidget("KHOPENAPI.KHOpenAPICtrl.1")
        self.order_worker.ocx = self.kiwoom

        # 연결 시그널
        try:
            self.kiwoom.OnEventConnect.connect(self._on_event_connect)
        except Exception as e:
            print("Warning: OnEventConnect connect failed", e)
        try:
            self.kiwoom.OnReceiveTrData.connect(self._on_receive_tr_data)
        except Exception:
            pass
        try:
            self.kiwoom.OnReceiveRealData.connect(self._on_receive_real_data)
        except Exception:
            pass
        try:
            self.kiwoom.OnReceiveChejanData.connect(self._on_receive_chejan_data)
        except Exception:
            pass

        # UI 설정
        self._build_ui()

        # 로그인
        try:
            self.kiwoom.dynamicCall("CommConnect()")
            self.log("로그인 창을 열었습니다. 로그인 완료 시까지 대기합니다...")
            self.login_event_loop.exec_()
        except Exception as e:
            self.log(f"CommConnect 예외: {e}")

        # 타이머: 1초마다 전략/상태 점검
        self.timer = QTimer()
        self.timer.setInterval(1000)
        self.timer.timeout.connect(self._timer_tick)
        self.timer.start()

        # 시뮬레이터/장외 현재가 보장용 타이머 (0.8s)
        self.sim_timer = QTimer()
        self.sim_timer.setInterval(800)
        self.sim_timer.timeout.connect(self._simulate_after_hours_prices)
        self.sim_timer.start()

    # -----------------------------
    # UI
    # -----------------------------
    def _build_ui(self):
        central = QWidget()
        vbox = QVBoxLayout()

        # 연결 표시
        h1 = QHBoxLayout()
        self.lbl_connect = QLabel("Not connected")
        h1.addWidget(self.lbl_connect)

        btn_get_acc = QPushButton("계좌 조회")
        btn_get_acc.clicked.connect(self._btn_get_account)
        h1.addWidget(btn_get_acc)

        btn_balance = QPushButton("잔고 조회(TR)")
        btn_balance.clicked.connect(self._request_account_balance)
        h1.addWidget(btn_balance)

        vbox.addLayout(h1)

        # 모니터 종목 UI
        h2 = QHBoxLayout()
        left_v = QVBoxLayout()
        self.input_code = QLineEdit()
        self.input_code.setPlaceholderText("종목코드(예:003550) 또는 종목명 입력")
        left_v.addWidget(self.input_code)

        btn_add = QPushButton("추가")
        btn_add.clicked.connect(self._btn_add_code)
        left_v.addWidget(btn_add)

        btn_remove = QPushButton("선택삭제")
        btn_remove.clicked.connect(self._btn_remove_selected)
        left_v.addWidget(btn_remove)

        btn_reg_real = QPushButton("실시간 등록")
        btn_reg_real.clicked.connect(self._btn_register_real)
        left_v.addWidget(btn_reg_real)

        h2.addLayout(left_v)

        right_v = QVBoxLayout()
        right_v.addWidget(QLabel("모니터 종목 (현재가 표시)"))
        self.list_widget = QListWidget()
        right_v.addWidget(self.list_widget)

        h2.addLayout(right_v)
        vbox.addLayout(h2)

        # 전략 파라미터
        param_h = QHBoxLayout()
        param_h.addWidget(QLabel("매수 비중(%)"))
        self.spin_alloc = QDoubleSpinBox()
        self.spin_alloc.setRange(0.1, 100)
        self.spin_alloc.setValue(self.allocation_pct)
        param_h.addWidget(self.spin_alloc)

        param_h.addWidget(QLabel("익절(%)"))
        self.spin_take = QDoubleSpinBox()
        self.spin_take.setRange(0.1, 100)
        self.spin_take.setValue(self.take_profit_pct)
        param_h.addWidget(self.spin_take)

        param_h.addWidget(QLabel("손절(%)"))
        self.spin_stop = QDoubleSpinBox()
        self.spin_stop.setRange(0.1, 100)
        self.spin_stop.setValue(self.stop_loss_pct)
        param_h.addWidget(self.spin_stop)

        vbox.addLayout(param_h)

        # 자동매매 ON/OFF
        auto_h = QHBoxLayout()
        self.btn_auto = QPushButton("자동매매 OFF")
        self.btn_auto.setCheckable(True)
        self.btn_auto.clicked.connect(self._toggle_auto)
        auto_h.addWidget(self.btn_auto)

        self.btn_manual_buy = QPushButton("수동매수")
        self.btn_manual_buy.clicked.connect(self._manual_buy)
        auto_h.addWidget(self.btn_manual_buy)

        self.btn_manual_sell = QPushButton("수동매도")
        self.btn_manual_sell.clicked.connect(self._manual_sell)
        auto_h.addWidget(self.btn_manual_sell)

        vbox.addLayout(auto_h)

        # 로그창
        vbox.addWidget(QLabel("로그"))
        self.log_widget = QListWidget()
        vbox.addWidget(self.log_widget)

        central.setLayout(vbox)
        self.setCentralWidget(central)

    # -----------------------------
    # 도우미 함수
    # -----------------------------
    def _extract_code_from_item(self, item_text):
        if not item_text:
            return None
        if '(' in item_text and ')' in item_text:
            try:
                inner = item_text.split('(')[-1].split(')')[0]
                return inner.split()[0]
            except:
                pass
        # if user just put code
        return item_text.strip()

    def _is_in_manual_cooldown(self, code):
        ts = self.manual_action_ts.get(code)
        if not ts:
            return False
        return (time.time() - ts) < self.manual_cooldown

    # -----------------------------
    # 로그인 / 계좌
    # -----------------------------
    def _on_event_connect(self, err_code, *args):
        try:
            if int(err_code) == 0:
                self.connected = True
                self.lbl_connect.setText("Connected")
                self.log("로그인 성공")

                accounts_str = None
                try:
                    accounts_str = self.kiwoom.dynamicCall("GetLoginInfo(QString)", "ACCNO")
                except Exception as e:
                    self.log(f"GetLoginInfo 예외: {e}")

                if accounts_str:
                    # 계좌 문자열은 "123-45-6789;..." 형태일 수 있으므로 첫 항목만 취함
                    for acc in str(accounts_str).split(';'):
                        if acc.strip():
                            # remove hyphens and whitespace
                            self.account = acc.strip().replace("-", "").replace(" ", "")
                            break
                    self.log(f"계좌: {self.account}")

                # (선택) 계좌 비밀번호 창 열기 등
                try:
                    QTimer.singleShot(1500, lambda: self.kiwoom.dynamicCall("KOA_Functions(QString, QString)", "ShowAccountWindow", ""))
                except Exception:
                    pass

            else:
                self.connected = False
                self.lbl_connect.setText("Not connected")
                self.log(f"로그인 실패 코드: {err_code}")

        finally:
            if self.login_event_loop.isRunning():
                self.login_event_loop.exit()

    def _btn_get_account(self):
        if self.account:
            self.log(f"계좌: {self.account}")
        else:
            self.log("계좌 없음")

    # -----------------------------
    # 모니터 관리
    # -----------------------------
    def _btn_add_code(self):
        text = self.input_code.text().strip()
        if not text:
            QMessageBox.warning(self, "입력 오류", "종목을 입력하세요.")
            return

        code, name = None, text
        # 숫자처럼 보이면 그대로 코드 (ensure leading zeros kept)
        if text.isdigit():
            code = text.zfill(6)
            try:
                n = self.kiwoom.dynamicCall("GetMasterCodeName(QString)", code).strip()
                if n:
                    name = n
            except Exception:
                pass
        else:
            markets = ["0", "10", "3"]
            for m in markets:
                try:
                    raw = self.kiwoom.dynamicCall("GetCodeListByMarket(QString)", m)
                except Exception:
                    raw = ""
                codes = str(raw).split(';') if raw else []
                for c in codes:
                    if not c:
                        continue
                    try:
                        n = self.kiwoom.dynamicCall("GetMasterCodeName(QString)", c).strip()
                    except Exception:
                        n = ""
                    if n == text:
                        code = c
                        name = n
                        break
                if code:
                    break

        if not code:
            QMessageBox.warning(self, "종목 없음", f"'{text}'을 찾을 수 없습니다.")
            return

        if code not in self.monitor_list:
            self.monitor_list.append(code)
            # 초기 표시: 이름 (코드)
            self.list_widget.addItem(f"{name} ({code})")
            self.log(f"추가됨: {name} ({code})")
        else:
            QMessageBox.information(self, "중복", "이미 추가된 종목입니다.")

    def _btn_remove_selected(self):
        row = self.list_widget.currentRow()
        if row < 0:
            return
        item_text = self.list_widget.item(row).text()
        code = self._extract_code_from_item(item_text)

        if code in self.monitor_list:
            self.monitor_list.remove(code)
        if code in self.positions:
            del self.positions[code]
        if code in self.current_price:
            del self.current_price[code]

        self.list_widget.takeItem(row)
        self.log(f"삭제됨: {item_text}")

    def _btn_register_real(self):
        if not self.monitor_list:
            QMessageBox.information(self, "정보", "종목을 먼저 추가하세요.")
            return
        codes = ";".join(self.monitor_list)
        fids = "10;13;20;11"  # 현재가, 거래량, 시가, 전일대비
        try:
            # screenNo "9000" (string), codes semicolon separated, fid list, replace flag "0"
            self.kiwoom.dynamicCall("SetRealReg(QString, QString, QString, QString)", "9000", codes, fids, "0")
            self.log(f"실시간 등록 완료: {codes}")
        except Exception as e:
            self.log(f"등록 실패: {e}")

    # -----------------------------
    # 수동 주문
    # -----------------------------
    def _manual_buy(self):
        item = self.list_widget.currentItem()
        if not item:
            QMessageBox.information(self, "선택 없음", "종목을 선택하세요.")
            return

        code = self._extract_code_from_item(item.text())
        # check manual cooldown
        if self._is_in_manual_cooldown(code):
            self.log(f"[수동매수] {code} 최근 수동 액션으로 인해 쿨다운 중")
            return

        price = self.current_price.get(code)
        if price is None:
            QMessageBox.warning(self, "가격 없음", "현재가 없음 — 실시간 등록 후 1~2초 기다려보세요.")
            return

        qty = 1  # UI 확장 가능
        self._enqueue_order(code, 1, qty, price, "03", "MANUAL_BUY")
        # provisional
        self.positions[code] = {"qty": qty, "buy_price": price}
        self.manual_action_ts[code] = time.time()
        self.log(f"[수동 매수 요청] {code} qty={qty} price={price}")

    def _manual_sell(self):
        item = self.list_widget.currentItem()
        if not item:
            QMessageBox.information(self, "선택 없음", "종목을 선택하세요.")
            return

        code = self._extract_code_from_item(item.text())
        pos = self.positions.get(code)
        if not pos:
            QMessageBox.warning(self, "보유 없음", "보유 중인 수량이 없습니다.")
            return

        # check cooldown
        if self._is_in_manual_cooldown(code):
            self.log(f"[수동매도] {code} 쿨다운 중")
            return

        price = self.current_price.get(code)
        if price is None:
            QMessageBox.warning(self, "가격 없음", "현재가 없음.")
            return

        qty = pos['qty']
        self._enqueue_order(code, 2, qty, price, "03", "MANUAL_SELL")
        del self.positions[code]
        self.manual_action_ts[code] = time.time()
        self.log(f"[수동 매도 요청] {code} qty={qty} price={price}")

    # -----------------------------
    # TR 수신
    # -----------------------------
    def _on_receive_tr_data(self, screen_no, rqname, trcode, recordname, prev_next,
                            data_len, err_code, msg1, msg2):
        try:
            # 여러가지 rqname 표기(환경마다 다름)을 고려
            if rqname in ("계좌평가현황요청", "OPW00018", "opw00018_req", "계좌평가현황"):
                cnt_raw = self.kiwoom.dynamicCall("GetRepeatCnt(QString, QString)", trcode, rqname)
                cnt = int(cnt_raw or 0)
                if cnt == 0:
                    self.log("[잔고] 보유 종목 없음")
                    return

                for i in range(cnt):
                    종목명 = self._get_comm(trcode, rqname, i, "종목명")
                    보유수량 = int(self._get_comm(trcode, rqname, i, "보유수량") or 0)
                    매입가 = int(self._get_comm(trcode, rqname, i, "매입가") or 0)
                    현재가 = int(self._get_comm(trcode, rqname, i, "현재가") or 0)
                    평가금액 = int(self._get_comm(trcode, rqname, i, "평가금액") or 0)
                    손익금액 = int(self._get_comm(trcode, rqname, i, "손익금액") or 0)

                    self.log(f"[잔고] {종목명} | 수량:{보유수량} | 매입가:{매입가} | 현재가:{현재가} | 평가:{평가금액} | 손익:{손익금액}")
        except Exception as e:
            self.log(f"[TR 에러] {e}")

    def _get_comm(self, trcode, rqname, index, field):
        try:
            return str(self.kiwoom.dynamicCall("GetCommData(QString, QString, int, QString)", trcode, rqname, index, field)).strip()
        except Exception:
            return ""

    # -----------------------------
    # 실시간 데이터
    # -----------------------------
    def _on_receive_real_data(self, *args):
        try:
            sCode = args[0] if len(args) > 0 else None
            sRealType = args[1] if len(args) > 1 else None

            if sRealType == "주식체결" and sCode:
                raw = self.kiwoom.dynamicCall("GetCommRealData(QString, int)", sCode, 10)
                if raw is None:
                    return
                price = None
                try:
                    price = abs(int(str(raw).replace(",", "").replace("+", "").replace("-", "").strip()))
                except Exception:
                    try:
                        price = int(float(str(raw)))
                    except Exception:
                        price = None
                if price is None:
                    return

                # store price keyed by pure code (e.g., "003550")
                self.current_price[sCode] = price

                # UI 업데이트
                for i in range(self.list_widget.count()):
                    item = self.list_widget.item(i)
                    code = self._extract_code_from_item(item.text())
                    if code == sCode:
                        name_part = item.text().split("(")[0].strip()
                        item.setText(f"{name_part} ({code}) {price:,}")
        except Exception as e:
            print("RealData Error:", e)

    # -----------------------------
    # 체결/잔고 이벤트 (선택)
    # -----------------------------
    def _on_receive_chejan_data(self, *args):
        # 권장: 여기에 GetChejanData(fid)로 체결확인 후 positions/잔고 동기화 구현
        pass

    # -----------------------------
    # 자동매매
    # -----------------------------
    def _toggle_auto(self):
        if self.btn_auto.isChecked():
            self.allocation_pct = float(self.spin_alloc.value())
            self.take_profit_pct = float(self.spin_take.value())
            self.stop_loss_pct = float(self.spin_stop.value())
            self.btn_auto.setText("자동매매 ON (Running)")
            self.log("자동매매 시작")
        else:
            self.btn_auto.setText("자동매매 OFF")
            self.log("자동매매 중지")

    def _timer_tick(self):
        self.status.showMessage(f"Connected:{self.connected} | Monitored:{len(self.monitor_list)}")
        if self.btn_auto.isChecked():
            self.allocation_pct = float(self.spin_alloc.value())
            self.take_profit_pct = float(self.spin_take.value())
            self.stop_loss_pct = float(self.spin_stop.value())
            self._run_strategy_cycle()

    def _run_strategy_cycle(self):
        for code in list(self.monitor_list):
            # skip if recent manual action
            if self._is_in_manual_cooldown(code):
                continue

            price = self.current_price.get(code)
            if not price:
                continue

            pos = self.positions.get(code)
            if not pos:
                qty = self._compute_qty(price)
                if qty <= 0:
                    continue
                self._enqueue_order(code, 1, qty, price, "03", "AUTO_BUY")
                # provisional pos
                self.positions[code] = {"qty": qty, "buy_price": price}
                self.log(f"[AUTO] 매수신호 -> {code} qty={qty} price={price}")
            else:
                buy_price = pos["buy_price"]
                change_pct = (price - buy_price) / buy_price * 100.0
                if change_pct >= self.take_profit_pct:
                    qty = pos["qty"]
                    self._enqueue_order(code, 2, qty, price, "03", "AUTO_TP_SELL")
                    del self.positions[code]
                    self.log(f"[AUTO] 익절 매도 -> {code} qty={qty} price={price} profit={change_pct:.2f}%")
                elif change_pct <= -self.stop_loss_pct:
                    qty = pos["qty"]
                    self._enqueue_order(code, 2, qty, price, "03", "AUTO_SL_SELL")
                    del self.positions[code]
                    self.log(f"[AUTO] 손절 매도 -> {code} qty={qty} price={price} loss={change_pct:.2f}%")

    def _compute_qty(self, price):
        assumed_total = 1_000_000
        amount = assumed_total * (self.allocation_pct / 100.0)
        qty = int(amount / price) if price > 0 else 0
        return max(qty, 1)

    # -----------------------------
    # 주문 큐 입력
    # -----------------------------
    def _enqueue_order(self, code, order_type, qty, price, hoga="03", order_name="ORDER"):
        if not self.account:
            QMessageBox.warning(self, "계좌 없음", "계좌가 설정되지 않았습니다.")
            return

        order = {
            "screen": "2000",
            "acc": self.account,
            "order_type": int(order_type),
            "code": code,
            "qty": int(qty),
            "price": int(price),
            "hoga": hoga,
            "order_name": order_name
        }
        self.order_q.put(order)
        self.log(f"[Queue] 주문 큐에 추가 -> {order_name} {code} {order_type} qty={qty} price={price}")

    # -----------------------------
    # 시뮬레이터: 장 종료 후에도 현재가를 채워 테스트할 수 있게 함
    # -----------------------------
    def _simulate_after_hours_prices(self):
        # If market closed (after 15:30 or before 09:00), generate/update simulated prices for monitored codes
        now = datetime.datetime.now().time()
        market_open = datetime.time(9, 0, 0)
        market_close = datetime.time(15, 30, 0)
        is_open = (market_open <= now <= market_close)

        if is_open:
            return  # during market hours, rely on real updates

        # after hours -> ensure every monitored code has a price (simulate small random walk)
        for code in self.monitor_list:
            if code not in self.current_price:
                # initial simulated price (if we have no previous price)
                self.current_price[code] = random.randint(1000, 20000)
            else:
                # small random walk
                cur = self.current_price[code]
                delta = random.randint(-50, 50)
                new = max(100, cur + delta)
                self.current_price[code] = new

            # update UI item if present
            for i in range(self.list_widget.count()):
                item = self.list_widget.item(i)
                item_code = self._extract_code_from_item(item.text())
                if item_code == code:
                    name_part = item.text().split("(")[0].strip()
                    item.setText(f"{name_part} ({code}) {self.current_price[code]:,}")

    # -----------------------------
    # 로그
    # -----------------------------
    def log(self, msg):
        time_str = datetime.datetime.now().strftime("%H:%M:%S")
        self.log_widget.addItem(f"{time_str} | {msg}")
        self.log_widget.scrollToBottom()
        print(f"{time_str} | {msg}")

    # -----------------------------
    # 잔고조회 요청
    # -----------------------------
    def _request_account_balance(self):
        if not self.account:
            QMessageBox.warning(self, "계좌 없음", "계좌가 없습니다.")
            return

        try:
            self.kiwoom.dynamicCall("SetInputValue(QString, QString)", "계좌번호", self.account)
            self.kiwoom.dynamicCall("SetInputValue(QString, QString)", "비밀번호", "")
            # 일부 환경에서는 파라미터명 다름 -> "비밀번호입력매체" vs "비밀번호입력매체구분"
            try:
                self.kiwoom.dynamicCall("SetInputValue(QString, QString)", "비밀번호입력매체구분", "00")
            except Exception:
                try:
                    self.kiwoom.dynamicCall("SetInputValue(QString, QString)", "비밀번호입력매체", "00")
                except Exception:
                    pass
            # OPW00018 TR 호출 (환경에 따라 OPW00004 등 변경)
            self.kiwoom.dynamicCall("CommRqData(QString, QString, int, QString)",
                                    "계좌평가현황요청", "OPW00018", 0, "6000")
            self.log("잔고 조회(TR) 요청 보냄")
        except Exception as e:
            self.log(f"잔고조회 예외: {e}")

    # -----------------------------
    # Cleanup
    # -----------------------------
    def closeEvent(self, event):
        if hasattr(self, "order_worker") and self.order_worker:
            self.order_worker.stop()
            self.order_worker.join(timeout=2)
        try:
            if self.monitor_list:
                self.kiwoom.dynamicCall("SetRealRemove(QString, QString)", "9000", ";".join(self.monitor_list))
        except Exception:
            pass
        event.accept()


# -----------------------------
# 실행부
# -----------------------------
if __name__ == "__main__":
    app = QApplication(sys.argv)
    win = KiwoomAutoTrader()
    win.show()
    sys.exit(app.exec_())
