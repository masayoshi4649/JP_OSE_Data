"""先物・オプションの追加・更新分を原本と照合し、Git で送信する。"""

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
from pathlib import Path
import sys
import zlib

from prepare_data import (
    DATA_FOLDERS, git, inventory, prepare_file, same_metadata, save_text,
    verify_files, verify_index,
)


ORIGIN = "https://github.com/masayoshi4649/JP_OSE_Data"


def names(repo: Path, *args: str) -> set[str]:
    """Git が NUL 区切りで出力したファイル名を取得する。

    引数:
        repo (Path): リポジトリのルート。
        args (str): -z を含む Git の引数。
    返り値:
        set[str]: リポジトリ相対パスの集合。
    """
    output = git(repo, "--no-optional-locks", *args)
    return set(output.decode("utf-8").split("\0")) - {""}


def check_repository(repo: Path) -> None:
    """作業場所、ブランチ、取得先と送信先、原本の追跡状態を確認する。

    引数:
        repo (Path): 起動ファイルのあるディレクトリ。
    返り値:
        None: 想定外の設定や競合があれば停止する。
    """
    root = Path(git(repo, "rev-parse", "--show-toplevel").decode().strip())
    if root.resolve() != repo or git(repo, "branch", "--show-current").strip() != b"main":
        raise RuntimeError("このリポジトリの main ブランチで実行してください。")
    for options in ((), ("--push",)):
        urls = git(repo, "remote", "get-url", *options, "--all", "origin").decode().splitlines()
        if len(urls) != 1 or urls[0] not in (ORIGIN, ORIGIN + ".git"):
            raise RuntimeError(f"origin の取得先と送信先が {ORIGIN} か確認してください。")
    if git(repo, "ls-files", "--unmerged"):
        raise RuntimeError("未解決の競合があります。")
    tracked = names(repo, "ls-files", "-z", "--", *DATA_FOLDERS)
    if any(path.endswith(".jsonl") for path in tracked):
        raise RuntimeError("原本の JSONL が Git に登録されています。送信を中止します。")


def outgoing(repo: Path, base: str, head: str, targets: set[str]) -> set[str]:
    """リモートから進んだ各コミットが対象データの追加・更新だけか調べる。

    引数:
        repo (Path): リポジトリのルート。
        base (str): 取得済みの origin/main のコミット番号。
        head (str): ローカルのコミット番号。
        targets (set[str]): 登録可能な全データの相対パス。
    返り値:
        set[str]: 未送信コミットに含まれるデータの相対パス。
    """
    if base == head:
        return set()
    if git(repo, "merge-base", base, head).decode().strip() != base:
        raise RuntimeError("origin/main が進んでいます。変更を確認して統合後に再実行してください。")
    paths = set()
    for line in git(repo, "rev-list", "--parents", f"{base}..{head}").decode().splitlines():
        ids = line.split()
        if len(ids) != 2:
            raise RuntimeError("未送信のマージコミットがあります。自動送信を中止します。")
        diff = git(repo, "diff", "--name-status", "--no-renames", "-z", ids[1], ids[0])
        fields = diff.decode().split("\0")[:-1]
        if not fields or set(fields[::2]) - {"A", "M"} or set(fields[1::2]) - targets:
            raise RuntimeError(f"データ更新以外の未送信コミットがあります。{ids[0]}")
        paths.update(fields[1::2])
    return paths


def read_cache(repo: Path, manifest: Path) -> dict[str, dict]:
    """全件照合と差分照合に共通の検証記録を読み込む。

    引数:
        repo (Path): リポジトリのルート。
        manifest (Path): 検証記録のファイル。
    返り値:
        dict[str, dict]: 送信先パス別の記録。利用できないときは空辞書。
    """
    if manifest.exists():
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
            if data["version"] == 1 and data["repo"] == str(repo):
                return {row["destination"]["path"]: row for row in data["records"]}
        except (KeyError, TypeError, ValueError):
            print("検証記録を読み取れないため、全件を再照合します。")
    return {}


def select_changes(repo: Path, sources: dict[str, str], cache: dict, pending: set[str]) -> set[str]:
    """Git の差分と追跡対象外の原本の変更を合わせ、再照合するデータを選ぶ。

    引数:
        repo (Path): リポジトリのルート。
        sources (dict[str, str]): 登録候補から原本への対応。
        cache (dict): 前回の検証記録。
        pending (set[str]): 未送信コミットの対象。
    返り値:
        set[str]: 圧縮・再照合する登録候補の相対パス。
    """
    tracked = names(repo, "ls-tree", "-r", "--name-only", "-z", "HEAD", "--", *DATA_FOLDERS)
    missing = tracked - sources.keys()
    if missing:
        raise RuntimeError(f"追跡中のデータが見つかりません。削除は送信しません。{min(missing)}")
    diff = ("--no-renames", "--name-only", "-z", "--", *DATA_FOLDERS)
    staged = names(repo, "diff", "--cached", *diff)
    unstaged = names(repo, "diff", *diff)
    if staged & unstaged or staged - sources.keys():
        raise RuntimeError("データのステージ内容と作業ファイルが異なります。変更を確認してください。")
    changed = pending | staged | unstaged | (sources.keys() - tracked)

    # ----------------------------------------
    for path, source in sources.items():
        row = cache.get(path)
        if (
            not row or row["source"]["path"] != source
            or not same_metadata(repo, row["source"])
            or not same_metadata(repo, row["destination"])
        ):
            changed.add(path)
    return changed


def register(repo: Path, paths: set[str], commit: bool = False) -> None:
    """パスをリテラルかつ NUL 区切りで指定し、選択したデータだけを登録する。

    引数:
        repo (Path): リポジトリのルート。
        paths (set[str]): 登録候補の相対パス。
        commit (bool): 真なら対象限定のコミット、偽ならステージを行う。
    返り値:
        None: 失敗時は例外を送出する。
    """
    if not paths:
        return
    args = ["commit", "--only", "-m", "先物・オプションデータを更新"] if commit else ["add"]
    git(repo, "--literal-pathspecs", *args, "--pathspec-from-file=-", "--pathspec-file-nul",
        stdin=("\0".join(sorted(paths)) + "\0").encode("utf-8"))


def push(repo: Path, base: str, head: str) -> None:
    """検証済みのコミットだけを通常送信し、通信エラー時は反映を確認して一度再試行する。

    引数:
        repo (Path): リポジトリのルート。
        base (str): 取得時のリモートのコミット番号。
        head (str): 検証済みのコミット番号。
    返り値:
        None: リモートへの反映を確認できない場合は例外を送出する。
    """
    transient = ("timed out", "connection reset", "remote end hung up", "http 5", "error: 5")
    for attempt in range(2):
        check_repository(repo)
        if git(repo, "rev-parse", "HEAD").decode().strip() != head:
            raise RuntimeError("照合後にローカルのコミットが変わりました。")
        failure = None
        try:
            git(repo, "push", "--no-follow-tags", "origin", f"{head}:refs/heads/main")
        except RuntimeError as error:
            failure = error
        remote = git(repo, "ls-remote", "--heads", "origin", "main").decode().split()
        if remote and remote[0] == head:
            return
        if failure is None:
            raise RuntimeError("プッシュ後の origin/main が検証済みのコミットと一致しません。")
        if attempt or not remote or remote[0] != base or not any(s in str(failure).lower() for s in transient):
            raise failure
        print("通信エラーのため、プッシュを一度再試行します。")


def upload(repo: Path, check: bool, full: bool) -> None:
    """差分を照合して登録し、送信先に反映する。

    引数:
        repo (Path): リポジトリのルート。
        check (bool): 真ならローカルの候補確認だけを行う。
        full (bool): 真なら全件の内容を再照合する。
    返り値:
        None: 失敗時は後続処理を止め、例外を送出する。
    """
    check_repository(repo)
    work = repo / git(repo, "rev-parse", "--git-path", "ose-data-upload").decode().strip()
    manifest = work / "manifest.json"
    head = git(repo, "rev-parse", "HEAD").decode().strip()
    if not check:
        print("origin/main の状態を確認しています。")
        git(repo, "fetch", "--no-tags", "origin", "refs/heads/main:refs/remotes/origin/main")
    base = git(repo, "for-each-ref", "--format=%(objectname)", "refs/remotes/origin/main").decode().strip()
    if not base and not check:
        raise RuntimeError("origin/main が見つかりません。")

    # ----------------------------------------
    paths = inventory(repo)
    sources = {p: p for p in paths if not p.endswith(".jsonl")}
    sources.update({p + ".gz": p for p in paths if p.endswith(".jsonl")})
    pending = outgoing(repo, base, head, set(sources)) if base else set()
    cache = {} if full else read_cache(repo, manifest)
    changed = select_changes(repo, sources, cache, pending)
    print(f"全 {len(sources):,} 件、再照合候補 {len(changed):,} 件、未送信コミット内 {len(pending):,} 件。")
    if check:
        for path in sorted(changed):
            print(path)
        print("確認のみ。ファイル変更や通信は行っていません。")
        return
    if not changed:
        print("差分はありません。コミットとプッシュは不要です。")
        return

    # ----------------------------------------
    work.mkdir(parents=True, exist_ok=True)
    with ThreadPoolExecutor(max_workers=4) as pool:
        tasks = {pool.submit(prepare_file, repo, work, sources[p]): sources[p] for p in sorted(changed)}
        for count, task in enumerate(as_completed(tasks), 1):
            try:
                row = task.result()
            except (OSError, RuntimeError, EOFError, zlib.error) as error:
                for other in tasks:
                    other.cancel()
                raise RuntimeError(f"圧縮・照合に失敗しました。{tasks[task]} ({error})") from error
            cache[row["destination"]["path"]] = row
            if count % 100 == 0 or count == len(tasks):
                print(f"圧縮・照合完了 {count:,} / {len(tasks):,} 件。")
    records = [cache[p] for p in sorted(sources)]
    selected = [cache[p] for p in sorted(changed)]
    files = changed | {sources[p] for p in changed}
    verify_files(repo, records, files)
    register(repo, changed)
    verify_index(repo, selected)
    verify_files(repo, records, files)
    git(repo, "-c", "core.whitespace=cr-at-eol", "diff", "--cached", "--check", "--", *DATA_FOLDERS)
    staged = names(repo, "diff", "--cached", "--no-renames", "--name-only", "-z", "--", *DATA_FOLDERS)
    if staged - changed or git(repo, "rev-parse", "HEAD").decode().strip() != head:
        raise RuntimeError("処理中にコミットまたはステージ内容が変わりました。")

    # ----------------------------------------
    if staged:
        check_repository(repo)
        register(repo, staged, commit=True)
        previous, head = head, git(repo, "rev-parse", "HEAD").decode().strip()
        if outgoing(repo, previous, head, set(sources)) != staged:
            raise RuntimeError("コミット内容が送信予定の一覧と異なります。")
        print(f"対象 {len(staged):,} 件をコミットしました。{head[:12]}")
        verify_index(repo, selected)
        verify_files(repo, records, files)
    git(repo, "diff", "--quiet", "HEAD", "--", *DATA_FOLDERS)
    git(repo, "diff", "--quiet", "--cached", "HEAD", "--", *DATA_FOLDERS)
    save_text(work / "targets.txt", "".join(p + "\n" for p in sorted(sources)))
    data = {"version": 1, "repo": str(repo), "records": records}
    save_text(manifest, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    if head == base:
        print("照合の結果、送信する差分はありません。")
        return
    sent = pending | staged
    size = sum(cache[p]["destination"]["size"] for p in sent)
    print(f"{len(sent):,} 件、{size:,} バイトを origin/main に送信します。")
    push(repo, base, head)
    print(f"反映確認完了。{ORIGIN} の main と {head} が一致しました。")


def main() -> int:
    """起動引数を解析し、処理結果をコマンドファイルへ返す。

    引数:
        なし。コマンドラインから --check または --full を受け取る。
    返り値:
        int: 正常終了は 0、処理失敗は 1。
    """
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="ローカルの差分候補のみ表示する")
    mode.add_argument("--full", action="store_true", help="全件の内容を再照合して差分を送信する")
    args = parser.parse_args()
    try:
        upload(Path.cwd().resolve(), args.check, args.full)
        return 0
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, EOFError, zlib.error) as error:
        print(f"エラー: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
