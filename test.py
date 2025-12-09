import sys
import time
import threading
import queue
from functools import partial
import datetime

import pandas as pd
from PyQt5.QtWidgets import (QApplication, QMainWindow, QWidget, QVBoxLayout,
                             QLabel, QLineEdit, QPushButton, QHBoxLayout, QSpinBox,
                             QDoubleSpinBox, QMessageBox, QStatusBar, QListWidget, QComboBox)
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

    def log(self, msg):
        print(msg)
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
                screen = str(order.get("screen", "1001"))
                acc = str(order.get("acc", "") or "")
                order_type = int(order.get("order_type", 1))
                code = str(order.get("code"))
                qty = int(order.get("qty", 0))
                price = int(order.get("price", 0))
                hoga = str(order.get("hoga", "03"))
                origin_order_number = ""
                sig = "SendOrder(QString,QString,QString,int,QString,int,int,QString)"
                params = (order_name, screen, acc, code, order_type, qty, price, hoga)

                ret = None
                if self.ocx is None:
                    print("[OrderWorker] OCX is None - cannot send order")
                else:
                    # Try tuple form first (works in many PyQt builds), else expand
                    try:
                        ret = self.ocx.dynamicCall("SendOrder(QString, QString, QString, int, QString, int, int, QString, QString)",[order_name, screen, acc, order_type, code, qty, price,hoga, origin_order_number]
                        )
                    except TypeError:
                        try:
                            ret = self.ocx.dynamicCall(sig, *params)
                        except Exception as e2:
                            raise e2
                print(f"[OrderWorker] SendOrder ret={ret} code={code} type={order_type} qty={qty} price={price}")
                if ret != 0:
                    self.log(f"[OrderWorker] SendOrder 호출 실패: ret={ret}")
                    print(order_name, screen, acc, order_type, code, qty, price, hoga)
                else:
                    self.log(f"[OrderWorker] SendOrder 호출 성공: {order_name} {code} qty={qty} price={price}")
            except Exception as e:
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
        self.setWindowTitle("Kiwoom Auto Trader")
        self.setGeometry(200, 200, 900, 640)
        self.status = QStatusBar()
        self.setStatusBar(self.status)

        # 데이터
        self.daily_data_df: pd.DataFrame = pd.DataFrame(columns=['시간', '시가', '고가', '저가', '종가', '거래량'])
        self.current_price = {}  # code -> 현재가
        self.positions = {}      # code -> {"qty": int, "buy_price": int}
        self.monitor_list = []   # 순수 코드 목록
        self.monitor_index = {}  # code → row 인덱스 매핑

        # manual action timestamps to prevent immediate auto re-entry
        self.manual_action_ts = {}  # code -> timestamp
        self.manual_cooldown = 0.1  # seconds cooldown after manual action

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
        self.kiwoom.OnReceiveConditionVer.connect(self._on_receive_condition_ver)
        self.kiwoom.OnReceiveTrCondition.connect(self._on_receive_tr_condition)
        self.kiwoom.OnReceiveRealCondition.connect(self._on_receive_real_condition)

        # UI 설정
        self._build_ui()

        # 조건식 저장
        self.conditions = {}  # 이름 -> index
        # 로그인
        try:
            self.kiwoom.dynamicCall("CommConnect()")
            self.log("로그인 창을 열었습니다. 로그인 완료 시까지 대기합니다...")
            self.login_event_loop.exec_()
        except Exception as e:
            self.log(f"CommConnect 예외: {e}")

        # 타이머
        self.timer = QTimer()
        self.timer.setInterval(1000)
        self.timer.timeout.connect(self._timer_tick)
        self.timer.start()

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

        # 🔥 계좌 선택 콤보박스 추가
        self.account_combo = QComboBox()
        self.account_combo.currentTextChanged.connect(self._on_account_selected)
        h1.addWidget(QLabel("계좌 선택"))
        h1.addWidget(self.account_combo)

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
        self.input_code.setPlaceholderText("종목코드 또는 종목명 입력")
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

        # 🔹 조건식 UI
        left_v.addWidget(QLabel("조건식 목록"))
        self.cond_list_widget = QListWidget()
        left_v.addWidget(self.cond_list_widget)

        self.btn_cond_monitor = QPushButton("선택 조건식 실시간 감시 시작")
        self.btn_cond_monitor.clicked.connect(self._start_selected_condition)
        left_v.addWidget(self.btn_cond_monitor)

        h2.addLayout(left_v)

        # -------------------------------------
        # 보유 종목 UI
        # -------------------------------------
        vbox.addWidget(QLabel("보유 종목"))
        self.hold_list_widget = QListWidget()
        vbox.addWidget(self.hold_list_widget)

        # 전략 파라미터
        param_h = QHBoxLayout()

        param_h.addWidget(QLabel("매수 방식"))
        self.combo_buy_mode = QComboBox()
        self.combo_buy_mode.addItems(["비중(%)", "고정 수량"])
        param_h.addWidget(self.combo_buy_mode)

        # ---- 비중 입력 ----
        param_h.addWidget(QLabel("매수 비중(%)"))
        self.spin_alloc = QDoubleSpinBox()
        self.spin_alloc.setRange(0.1, 100)
        self.spin_alloc.setValue(self.allocation_pct)
        param_h.addWidget(self.spin_alloc)

        # ---- 고정 수량 입력 ----
        param_h.addWidget(QLabel("매수 수량"))
        self.spin_fixed_qty = QSpinBox()
        self.spin_fixed_qty.setRange(1, 500000)
        self.spin_fixed_qty.setValue(10)  # 기본값
        param_h.addWidget(self.spin_fixed_qty)

        # 익절 / 손절 %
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

        auto_h.addWidget(QLabel("수량"))
        self.spin_qty = QSpinBox()
        self.spin_qty.setRange(1, 99999)
        self.spin_qty.setValue(1)
        auto_h.addWidget(self.spin_qty)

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

    # ============================================================
    # 보유종목 UI 갱신
    # ============================================================
    def _update_holdings_ui(self):
        """잔고 기반으로 보유종목 UI를 갱신 (모든 보유종목 완전 재생성)."""
        self.hold_list_widget.clear()

        for code, info in self.positions.items():
            name = info.get("name", "종목명없음")
            qty = info["qty"]
            buy = info["buy_price"]
            cur = info.get("current_price", self.current_price.get(code, 0))
            eval_price = info.get("eval_price", 0)
            profit = info.get("profit", 0)
            text = (
                f"({code}) {name} | "
                f"수량:{qty} | 매입가:{buy:,} | 현재가:{cur:,} | "
                f"평가:{eval_price:,} | 손익:{profit:,}"
            )
            self.hold_list_widget.addItem(text)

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
    def _on_account_selected(self, acc):
        if acc:
            self.account = acc
            self.log(f"선택한 계좌: {acc}")
    def _on_event_connect(self, err_code, *args):
        if int(err_code) == 0:
            self.connected = True
            self.lbl_connect.setText("Connected")
            self.log("로그인 성공")
            self.load_conditions()
            accounts_str = None
            try:
                accounts_str = self.kiwoom.dynamicCall("GetLoginInfo(QString)", "ACCNO")
            except Exception as e:
                self.log(f"GetLoginInfo 예외: {e}")

            # 🔥 계좌 목록 파싱
            acc_list = []
            if accounts_str:
                acc_list = [acc.strip() for acc in accounts_str.split(";") if acc.strip()]

            if not acc_list:
                self.log("계좌 없음")
            else:
                # 🔥 UI에 계좌 목록 채우기
                self.account_combo.clear()
                self.account_combo.addItems(acc_list)

                # 🔥 기본 선택 계좌 설정
                self.account = acc_list[0]
                self.log(f"기본 선택 계좌: {self.account}")
            # 로그인 성공 후 바로 잔고 조회
            QTimer.singleShot(1500, self._request_account_balance)
            # (선택) 계좌 비밀번호 창 열기 등
            # try:
            #     QTimer.singleShot(1500, lambda: self.kiwoom.dynamicCall("KOA_Functions(QString, QString)", "ShowAccountWindow", ""))
            # except Exception:
            #     pass

        else:
            self.connected = False
            self.lbl_connect.setText("Not connected")
            self.log(f"로그인 실패 코드: {err_code}")

        if self.login_event_loop.isRunning():
            self.login_event_loop.exit()

    def _btn_get_account(self):
        try:
            accounts_str = self.kiwoom.dynamicCall("GetLoginInfo(QString)", "ACCNO")
            if not accounts_str:
                self.log("계좌 조회 실패")
                return

            acc_list = [acc.strip() for acc in accounts_str.split(";") if acc.strip()]
            self.account_combo.clear()
            self.account_combo.addItems(acc_list)

            if acc_list:
                self.account = acc_list[0]
                self.log(f"계좌 목록 갱신 완료 → 기본 선택: {self.account}")

        except Exception as e:
            self.log(f"계좌 조회 버튼 예외: {e}")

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

        qty = self.spin_qty.value()  # 🔥 사용자가 입력한 수량

        self._enqueue_order(code, 1, qty, price, "03", "MANUAL_BUY")
        # 보유 포지션 업데이트 (단순 추가)
        if code in self.positions:
            self.positions[code]["qty"] += qty
        else:
            self.positions[code] = {"qty": qty, "buy_price": price}
        self.manual_action_ts[code] = time.time()
        self.log(f"[수동 매수 요청] {code} qty={qty} price={price}")

    def _manual_sell(self):
        item = self.list_widget.currentItem()
        if not item:
            QMessageBox.information(self, "선택 없음", "종목을 선택하세요.")
            return

        code = self._extract_code_from_item(item.text())
        # 잔고 TR 요청 후 positions 갱신
        self._request_account_balance()

        # TR이 완료될 때까지 간단히 대기 (최대 2초)
        loop = QEventLoop()
        QTimer.singleShot(2000, loop.quit)
        loop.exec_()
        pos = self.positions.get(code)

        if not pos:
            self.log(f"[수동매도] {code} positions 없음 -> 잔고 조회 요청")
            self._request_account_balance()
            QMessageBox.information(self, "정보", "잔고 조회 후 다시 시도하세요.")
            return

        # check cooldown
        if self._is_in_manual_cooldown(code):
            self.log(f"[수동매도] {code} 쿨다운 중")
            return

        price = self.current_price.get(code)
        if price is None:
            QMessageBox.warning(self, "가격 없음", "현재가 없음.")
            return

        qty = self.spin_qty.value()   # 🔥 매도할 수량
        have_qty = pos["qty"]

        if qty > have_qty:
            QMessageBox.warning(self, "수량 오류", f"보유수량 {have_qty}보다 많게 매도할 수 없습니다.")
            return

        self._enqueue_order(code, 2, qty, price, "03", "MANUAL_SELL")
        # 보유 수량 차감
        if qty == have_qty:
            del self.positions[code]
        else:
            self.positions[code]["qty"] -= qty

        self.manual_action_ts[code] = time.time()
        self.log(f"[수동 매도 요청] {code} qty={qty} price={price}")

    # -----------------------------
    # TR 수신
    # -----------------------------
    def _sync_positions_to_monitor(self):
        """보유 종목을 모니터링 목록과 UI에 자동 등록."""
        for code, info in self.positions.items():

            # 이미 모니터링 중이면 패스
            if code in self.monitor_list:
                continue

            # 모니터링 리스트 등록
            self.monitor_list.append(code)

            # UI 리스트 추가
            qty = info["qty"]
            self.list_widget.addItem(f"{code} | 보유수량:{qty}")

            # 실시간 등록 자동 설정 (체결, 호가, 등락률)
            try:
                self.kiwoom.dynamicCall(
                    "SetRealReg(QString, QString, QString, QString)",
                    "5000", code, "10;11;12;13", "1"
                )
            except Exception:
                pass

            self.log(f"[초기등록] 보유 종목 자동 모니터링 등록 -> {code}")

    def _on_receive_tr_data(self, screen_no, rqname, trcode, recordname, prev_next,
                            data_len, err_code, msg1, msg2):
        try:
            # 여러가지 rqname 표기(환경마다 다름)을 고려
            if rqname in ("계좌평가현황요청", "OPW00018", "opw00018_req", "계좌평가현황"):
                cnt_raw = self.kiwoom.dynamicCall("GetRepeatCnt(QString, QString)", trcode, rqname)
                cnt = int(cnt_raw or 0)
                if cnt == 0:
                    self.log("[잔고] 보유 종목 없음")
                    self.positions.clear()
                    self._update_holdings_ui()
                    return

                updated_positions = {}

                for i in range(cnt):
                    종목명 = self._get_comm(trcode, rqname, i, "종목명")
                    보유수량 = int(self._get_comm(trcode, rqname, i, "보유수량") or 0)
                    매입가 = int(self._get_comm(trcode, rqname, i, "매입가") or 0)
                    현재가 = int(self._get_comm(trcode, rqname, i, "현재가") or 0)
                    평가금액 = int(self._get_comm(trcode, rqname, i, "평가금액") or 0)
                    손익금액 = int(self._get_comm(trcode, rqname, i, "손익금액") or 0)

                    raw_code = self._get_comm(trcode, rqname, i, "종목번호") or ""
                    code = raw_code.replace("A", "").strip().zfill(6)
                    if 보유수량 > 0:
                        updated_positions[code] = {"name": 종목명,"current_price": 현재가,"qty": 보유수량, "buy_price": 매입가,
                            "eval_price": 평가금액,
                            "profit": 손익금액}

                    self.log(f"[잔고] {종목명} | 수량:{보유수량} | 매입가:{매입가} | 현재가:{현재가} | 평가:{평가금액} | 손익:{손익금액}")
                # positions 갱신
                self.positions = updated_positions

                # 보유 UI 갱신
                self._update_holdings_ui()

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

                self.current_price[sCode] = price

                # ------------------------------
                # (1) 모니터 종목 UI 업데이트
                # ------------------------------
                for i in range(self.list_widget.count()):
                    item = self.list_widget.item(i)
                    code = self._extract_code_from_item(item.text())
                    if code == sCode:
                        name_part = item.text().split("(")[0].strip()
                        item.setText(f"{name_part} ({code})  {price:,}")

                # ------------------------------
                # (2) 보유 종목 UI 업데이트
                # ------------------------------
                for i in range(self.hold_list_widget.count()):
                    item = self.hold_list_widget.item(i)

                    if item.text().startswith(sCode):
                        parts = item.text().split("|")
                        qty = parts[1].split(":")[1].strip()
                        buy = parts[2].split(":")[1].strip().replace(",", "")

                        new_text = f"{sCode} | 수량:{qty} | 매입가:{int(buy):,} | 현재가:{price:,}"
                        item.setText(new_text)
                        # 보유종목 UI
                self._update_holdings_ui()
        except Exception as e:
            print("RealData Error:", e)

    # -----------------------------
    # 체결/잔고 이벤트
    # -----------------------------
    def _safe_int(self, v, default=0):
        try:
            v = str(v).strip()
            if not v:
                return default
            return int(v)
        except:
            return default

    def _on_receive_chejan_data(self, gubun, item_cnt, fid_list):
        try:
            gubun = str(gubun).strip()

            # 공통 데이터
            code = str(self.kiwoom.dynamicCall("GetChejanData(int)", 9001)).strip()

            # ------------------------
            # 1) 체결 정보(gubun == "1")
            # ------------------------
            if gubun == "1":
                order_qty = self._safe_int(self.kiwoom.dynamicCall("GetChejanData(int)", 900))
                order_price = self._safe_int(self.kiwoom.dynamicCall("GetChejanData(int)", 901))
                order_type = str(self.kiwoom.dynamicCall("GetChejanData(int)", 907)).strip()  # 1=매도, 2=매수

                executed_qty = self._safe_int(self.kiwoom.dynamicCall("GetChejanData(int)", 911))
                executed_price = self._safe_int(self.kiwoom.dynamicCall("GetChejanData(int)", 910))

                # 체결 수량이 0이면 무시
                if executed_qty <= 0:
                    return

                # 매도 체결
                if order_type == "1":
                    if code in self.positions:
                        pos = self.positions[code]
                        pos['qty'] -= executed_qty
                        if pos['qty'] <= 0:
                            del self.positions[code]

                    self.log(f"[체결] 매도 {code} qty={executed_qty} price={executed_price}")

                # 매수 체결
                elif order_type == "2":
                    if code in self.positions:
                        pos = self.positions[code]
                        total_qty = pos['qty'] + executed_qty
                        avg_price = int((pos['buy_price'] * pos['qty'] + executed_price * executed_qty) / total_qty)
                        pos['qty'] = total_qty
                        pos['buy_price'] = avg_price
                    else:
                        self.positions[code] = {"qty": executed_qty, "buy_price": executed_price}

                    self.log(f"[체결] 매수 {code} qty={executed_qty} price={executed_price}")

            # ------------------------
            # 2) 잔고 정보(gubun == "0")
            # ------------------------
            elif gubun == "0":
                qty = self._safe_int(self.kiwoom.dynamicCall("GetChejanData(int)", 930))
                price = self._safe_int(self.kiwoom.dynamicCall("GetChejanData(int)", 931))

                if qty > 0:
                    self.positions[code] = {"qty": qty, "buy_price": price}
                else:
                    if code in self.positions:
                        del self.positions[code]

        except Exception as e:
            self.log(f"[Chejan 에러] {e}")

    # -----------------------------
    # 조건식 처리
    # -----------------------------
    def load_conditions(self):
        """GetConditionLoad 호출 → OnReceiveConditionVer 이벤트로 조건식 문자열 받음 → parse_conditions 호출"""

        try:
            ret = self.kiwoom.dynamicCall("GetConditionLoad()")
            if ret == 1:
                self.log("[조건식 요청] 조건식 불러오기 요청 완료")
            else:
                self.log(f"[조건식 요청 실패] GetConditionLoad 반환값: {ret}")
        except Exception as e:
            self.log(f"[조건식 요청 예외] {e}")

    def _on_receive_condition_ver(self, screen_no, msg):
        """
        OnReceiveConditionVer 이벤트 핸들러
        screen_no : str
        msg : str -> 'GetConditionNameList()로 가져올 수 있음'
        """
        try:
            raw_conditions = self.kiwoom.dynamicCall("GetConditionNameList()")
            self.parse_conditions(raw_conditions)
            self.log("[조건식 이벤트] 조건식 로드 완료")
        except Exception as e:
            self.log(f"[조건식 이벤트 예외] {e}")

    def parse_conditions(self, raw):
        """raw 문자열을 파싱하여 UI에 표시"""
        if not raw:
            self.log("[조건식 파싱] 조건식 문자열이 비어 있음")
            return
        condition_list = raw.split(";")
        self.conditions = {}
        self.cond_list_widget.clear()
        for cond in condition_list:
            if "^" in cond:
                index, name = cond.split("^")
                self.conditions[name] = int(index)
                self.cond_list_widget.addItem(f"{name} ({index})")
        self.log(f"[조건식 로드] 총 {len(self.conditions)}개 조건식 불러옴")

    def _start_selected_condition(self):
        """UI에서 선택된 조건식 실시간 감시 시작"""
        item = self.cond_list_widget.currentItem()
        if not item:
            QMessageBox.warning(self, "선택 오류", "조건식을 선택하세요.")
            return

        cond_name = item.text().split("(")[0].strip()
        if cond_name not in self.conditions:
            QMessageBox.warning(self, "오류", f"조건식 '{cond_name}' 찾을 수 없음")
            return

        cond_index = self.conditions[cond_name]
        # 이미 등록된 조건식이면 중복 등록 방지
        if getattr(self, "active_condition", None) == (cond_name, cond_index):
            self.log(f"[조건식 감시 이미 활성화] {cond_name} (index={cond_index})")
            return

        try:
            screen_no = "0101"  # 화면번호는 다른 곳과 겹치지 않게
            ret = self.kiwoom.dynamicCall(
                "SendCondition(QString, QString, int, int)",
                [screen_no, cond_name, cond_index, 1]
            )
            if ret == 1:
                self.active_condition = (cond_name, cond_index)  # 등록 상태 기록
            self.log(f"[조건식 감시 시작] {cond_name} (index={cond_index}) -> {ret}")
        except Exception as e:
            self.log(f"[조건식 감시 실패] {cond_name} -> {e}")

    def _on_receive_real_condition(self, sScrNo, codeList, conditionName, condIndex, eventType):
        codes = codeList.split(";")
        for code in codes:
            if eventType == 1:  # 편입
                self.on_condition_enter(code, conditionName)
            elif eventType == 2:  # 이탈
                self.on_condition_exit(code, conditionName)
    def on_condition_enter(self, code, condition_name):
        """조건식 편입 이벤트"""
        self.log(f"[조건식 편입] {condition_name} → {code}")
        # -------------------------------
        # 모니터 종목 UI 등록
        # -------------------------------
        if code not in self.monitor_list:
            self.monitor_list.append(code)
            # 종목 이름 가져오기
            try:
                name = self.kiwoom.dynamicCall("GetMasterCodeName(QString)", code)
            except Exception:
                name = "Unknown"

            # UI에 표시: 이름(코드) | 조건
            self.list_widget.addItem(f"{name}({code}) | 조건:{condition_name}")

            # 실시간 등록
            try:
                self.kiwoom.dynamicCall(
                    "SetRealReg(QString, QString, QString, QString)",
                    "5000", code, "10;11;12;13", "1"
                )
            except Exception:
                pass

            self.log(f"[모니터 등록] 조건식 편입 → {name}({code})")

    def on_condition_exit(self, code, condition_name):
        """조건식 이탈 이벤트"""
        self.log(f"[조건식 이탈] {condition_name} → {code}")
        # 모니터 UI에서 제거
        if code in self.monitor_list:
            idx_to_remove = None
            for i in range(self.list_widget.count()):
                if self.list_widget.item(i).text().startswith(code):
                    idx_to_remove = i
                    break
            if idx_to_remove is not None:
                self.list_widget.takeItem(idx_to_remove)
            self.monitor_list.remove(code)
            self.log(f"[모니터 제거] 조건식 이탈 → {code}")

    def _on_receive_tr_condition(self, sScrNo, codeList, conditionName, condIndex, nNext):
        codes = codeList.split(";")
        for code in codes:
            if code:
                self.on_condition_enter(code, conditionName)
    # -----------------------------
    # 자동매매
    # -----------------------------
    def _toggle_auto(self):
        if self.btn_auto.isChecked():
            self.allocation_pct = float(self.spin_alloc.value())
            self.fixed_qty = int(self.spin_fixed_qty.value())
            self.buy_mode = self.combo_buy_mode.currentText()
            self.take_profit_pct = float(self.spin_take.value())
            self.stop_loss_pct = float(self.spin_stop.value())

            self.btn_auto.setText("자동매매 ON (Running)")
            self.log(f"자동매매 시작 - 매수 방식:{self.buy_mode}")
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
        mode = self.combo_buy_mode.currentText()

        # ---- 수량 입력 방식 ----
        if mode == "고정 수량":
            return max(int(self.spin_fixed_qty.value()), 1)

        # ---- 비중(%) 방식 ----
        assumed_total = 1_000_000
        amount = assumed_total * (self.spin_alloc.value() / 100.0)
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
            "screen": "1001",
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
            self.kiwoom.dynamicCall("SetInputValue(QString, QString)", "비밀번호입력매체구분", "00")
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
