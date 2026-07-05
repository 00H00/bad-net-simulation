#!/usr/bin/env python3
"""
netem_ctl.py

指定したネットワークインターフェースに対して、tc netemで
遅延(ジッター込み)とパケットロスを「このスクリプトの実行中だけ」再現し、
実行中はリアルタイムで転送バイト数・ロス数を表示するツール。

終了方法(Ctrl+C、killコマンド、予期しないエラーのいずれか)によらず、
終了時には必ずnetem設定を元に戻す。

使い方は次の1通りだけ:

    sudo python3 netem_ctl.py -i enp3s0 -l 2
    sudo python3 netem_ctl.py -i enp3s0 -d 100 -j 20 -l 2 --interval 1
    sudo python3 netem_ctl.py -i enp3s0 -l 2 --dry-run   # 実際には適用せず、コマンドだけ確認
"""

import argparse
import re
import signal
import subprocess
import sys
import time
from dataclasses import dataclass


def build_add_command(interface: str, delay_ms: float, jitter_ms: float, loss_percent: float) -> list[str]:
    """
    tc netem追加用のコマンドを組み立てる。

    戻り値はリスト形式(例: ["tc", "qdisc", "add", ...])にしている。
    文字列を結合してshell=Trueで実行する方式は、値にスペースや特殊文字が
    混じった場合に意図しない挙動を招きやすいため避ける。
    リスト+shell=Falseが安全な書き方の定石。
    """
    cmd = ["tc", "qdisc", "add", "dev", interface, "root", "netem"]

    if delay_ms > 0:
        cmd += ["delay", f"{delay_ms}ms"]
        if jitter_ms > 0:
            cmd += [f"{jitter_ms}ms"]

    if loss_percent > 0:
        cmd += ["loss", f"{loss_percent}%"]

    return cmd


def build_clear_command(interface: str) -> list[str]:
    """指定インターフェースのqdisc設定を初期状態に戻すコマンド。"""
    return ["tc", "qdisc", "del", "dev", interface, "root"]


def run_command(cmd: list[str], dry_run: bool) -> int:
    """
    組み立てたコマンドを実行する。

    - dry_run時は実行せず、内容を表示するだけにする
      (実機に対して意図しないコマンドをうっかり実行する事故を防ぐ安全弁)
    - 戻り値(returncode)で成否を判定する。「例外が飛ばなければ成功」と
      みなす書き方は、tcのようにエラー時でも標準出力に何か出すコマンドでは
      誤判定しやすいため避ける。
    """
    print(f"[実行コマンド] {' '.join(cmd)}")

    if dry_run:
        print("(--dry-run のため実際には実行していません)")
        return 0

    result = subprocess.run(cmd, capture_output=True, text=True)

    if result.returncode != 0:
        print(f"[エラー] コマンドが失敗しました (exit code={result.returncode})", file=sys.stderr)
        if result.stderr:
            print(result.stderr.strip(), file=sys.stderr)
        return result.returncode

    if result.stdout.strip():
        print(result.stdout.strip())

    return 0


@dataclass
class QdiscStats:
    """
    tc -s qdisc showの出力から取れる統計値をまとめる入れ物。

    生のタプルのまま扱わず、名前つきのフィールドに詰め替えておくと
    `stats.dropped_packets` のように書けて読みやすい。
    (「タプルの2番目の要素」のような書き方は、後で見たときに
     何を指しているか分からなくなりやすい)
    """
    sent_bytes: int
    sent_packets: int
    dropped_packets: int


# 例: "Sent 12345 bytes 100 pkt (dropped 5, overlimits 0 requeues 0)" にマッチする
_STATS_PATTERN = re.compile(
    r"Sent\s+(\d+)\s+bytes\s+(\d+)\s+pkt\s+\(dropped\s+(\d+)"
)


def parse_qdisc_stats(interface: str) -> QdiscStats | None:
    """
    `tc -s qdisc show dev <interface>` を実行し、送信バイト数/パケット数と
    ドロップ数を取り出す。

    パース失敗時はNoneを返す(例外を投げない)。
    この関数は監視ループの中で繰り返し呼ばれるため、一時的にtc側の出力が
    想定と違っても、ループ全体を落とさず「今回は取得できなかった」として
    継続できるようにするための設計。
    """
    result = subprocess.run(
        ["tc", "-s", "qdisc", "show", "dev", interface],
        capture_output=True,
        text=True,
    )

    if result.returncode != 0:
        return None

    match = _STATS_PATTERN.search(result.stdout)
    if not match:
        return None

    sent_bytes, sent_packets, dropped_packets = (int(g) for g in match.groups())
    return QdiscStats(sent_bytes=sent_bytes, sent_packets=sent_packets, dropped_packets=dropped_packets)


def format_stats_line(stats: QdiscStats) -> str:
    """
    統計値を1行の表示用文字列に整形する。

    重要な制約:
    tcの統計はドロップした「パケット数」は正確に取れるが、
    ドロップした「バイト数」そのものは提供されない。
    そのため、ここでは送信済みパケットの平均サイズから
    ロスバイト数を推定している(実測値ではない点に注意)。
    """
    total_packets = stats.sent_packets + stats.dropped_packets
    avg_packet_size = (stats.sent_bytes / stats.sent_packets) if stats.sent_packets > 0 else 0.0
    estimated_lost_bytes = int(stats.dropped_packets * avg_packet_size)
    loss_rate = (stats.dropped_packets / total_packets * 100) if total_packets > 0 else 0.0

    return (
        f"転送成功: {stats.sent_bytes:>10} bytes ({stats.sent_packets} pkt) | "
        f"ロス: {stats.dropped_packets:>6} pkt (推定 {estimated_lost_bytes} bytes) | "
        f"実測ロス率: {loss_rate:5.2f}%"
    )


class _StopRequested(Exception):
    """
    SIGTERM受信を「例外」として扱うための専用クラス。

    Ctrl+C(SIGINT)はPythonが自動的にKeyboardInterrupt例外に変換してくれるが、
    `kill <pid>` (SIGTERM) はデフォルトでは即座にプロセスを終了させてしまい、
    後片付けコード(finallyブロック)を通らない可能性がある。
    シグナルハンドラの中でこの例外を送出することで、SIGTERMもSIGINTと同じ
    try/finally経路に載せ、「終了方法によらず必ず1箇所で後片付けする」を保証する。
    """


def _raise_stop_requested(signum, frame):
    raise _StopRequested()


def run_session(interface: str, delay_ms: float, jitter_ms: float, loss_percent: float,
                 interval_sec: float, dry_run: bool) -> int:
    """
    netemを適用し、実行中はリアルタイムで統計を表示し続け、
    終了時(Ctrl+C / kill / 例外のいずれでも)に必ずnetem設定を解除するセッション。

    このスクリプトの使い方はこの関数の呼び出し1通りだけ、という設計にしている。
    add/clear/showのようにモードを分けると呼び出し側が「今どの状態か」を
    覚えておく必要が出てくるが、「起動している間だけ効果がある」という
    1つの振る舞いに絞ることで、使う側が状態を意識しなくてよくなる。
    """
    add_cmd = build_add_command(interface, delay_ms, jitter_ms, loss_percent)

    if run_command(add_cmd, dry_run) != 0:
        print("[エラー] netemの設定に失敗したため中断します。", file=sys.stderr)
        return 1

    if dry_run:
        # dry_runでは実際には何も適用していないので、監視ループも後片付けも不要
        return 0

    # SIGTERMもSIGINTと同じ経路(例外)で処理できるようにしておく
    signal.signal(signal.SIGTERM, _raise_stop_requested)

    print(f"\n[開始] {interface} でロス再現中です。Ctrl+C で終了します。\n")

    try:
        while True:
            stats = parse_qdisc_stats(interface)
            if stats is not None:
                # 行末を\rにして同じ行を上書きすることで、ログを流さずに
                # ダッシュボードのような見た目でリアルタイム表示する
                print(format_stats_line(stats), end="\r", flush=True)
            time.sleep(interval_sec)

    except (KeyboardInterrupt, _StopRequested):
        print("\n\n[終了要求を受信しました。後片付けをします]")

    finally:
        # 正常終了・Ctrl+C・killのどの経路でも必ずここを通り、netemを解除する。
        # 「実行中だけ不安定な状態を再現する」という要件の核心部分。
        run_command(build_clear_command(interface), dry_run=False)

    return 0


def parse_args() -> argparse.Namespace:
    """
    コマンドライン引数を定義する。

    サブコマンドを使わず、フラット(1階層)な引数だけにしているのは、
    このツールの使い方が「実行中だけ効果を再現する」という1パターンしか
    ないため。選択肢が1つしかない場面でサブコマンドを用意すると、
    使う側に不要な分岐(このモードは何のためにあるのか)を覚えさせてしまう。
    """
    parser = argparse.ArgumentParser(
        description="tc netemで、実行中だけジッター・パケットロスを再現し、統計をリアルタイム表示する"
    )
    parser.add_argument("-i", "--interface", required=True, help="対象インターフェース名 (例: enp3s0)")
    parser.add_argument("-d", "--delay", type=float, default=0, help="遅延(ms) デフォルト0")
    parser.add_argument("-j", "--jitter", type=float, default=0, help="ジッター(ms) デフォルト0")
    parser.add_argument("-l", "--loss", type=float, default=0, help="パケットロス率(%%) デフォルト0")
    parser.add_argument("--interval", type=float, default=1.0, help="統計表示の更新間隔(秒) デフォルト1.0")
    parser.add_argument("--dry-run", action="store_true", help="実際には適用せず、コマンド内容のみ表示する")

    return parser.parse_args()


def main() -> int:
    args = parse_args()

    if args.delay == 0 and args.loss == 0:
        print("[警告] delayもlossも0です。何も劣化させない設定になります。", file=sys.stderr)

    return run_session(
        interface=args.interface,
        delay_ms=args.delay,
        jitter_ms=args.jitter,
        loss_percent=args.loss,
        interval_sec=args.interval,
        dry_run=args.dry_run,
    )


if __name__ == "__main__":
    sys.exit(main())
