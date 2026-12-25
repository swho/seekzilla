#!/usr/bin/env bash
# 2026-12-25 SeekZilla: 查看官方 Rescuezilla 改了什麼，再自己決定要不要採用。
# SeekZilla 是獨立專案，不合併官方分支；這個腳本只下載官方的 commit 來列出，不會改動程式碼。
#
#   src/scripts/check-official.sh          列出上次看過之後的官方改動
#   src/scripts/check-official.sh done     把目前列出的都記為「看過了」（寫入 official-reviewed.txt）
#
# 看某一項的內容：git show <編號>        採用某一項：git cherry-pick -x <編號>
set -euo pipefail

URL="https://github.com/rescuezilla/rescuezilla.git"
REF="refs/remotes/official/master"
cd "$(git rev-parse --show-toplevel)"
MARK="src/scripts/official-reviewed.txt"
reviewed=$(tr -d '[:space:]' < "$MARK")

if [ "${1:-}" = "done" ]; then
    git rev-parse -q --verify "$REF^{commit}" > /dev/null || { echo "還沒有查看過官方改動，請先不加參數執行一次。"; exit 1; }
    git rev-parse "$REF" > "$MARK"
    echo "已記錄看到官方 $(git log -1 --format='%h（%ad）' --date=short "$REF")。請把 $MARK 一起 commit。"
    exit 0
elif [ $# -gt 0 ]; then
    echo "用法：$0 [done]"; exit 2
fi

git fetch --quiet --no-tags "$URL" "+refs/heads/master:$REF"
git cat-file -e "$reviewed^{commit}" 2> /dev/null || { echo "$MARK 裡的 commit $reviewed 不存在"; exit 1; }
if ! git merge-base --is-ancestor "$reviewed" "$REF"; then
    echo "注意：官方改寫過歷史，上次看過的 commit 已不在官方 master 上，以下清單可能重複。"
fi

count=$(git rev-list --count --no-merges "$reviewed..$REF")
if [ "$count" = 0 ]; then echo "官方沒有新的改動。"; exit 0; fi
echo "官方有 $count 項新改動（舊到新）："

# SeekZilla 自己改過的檔案：和上次看過的官方版本不同的檔案
ours=$(git diff --name-only --no-renames "$reviewed" HEAD | sort)
for c in $(git rev-list --reverse --no-merges "$reviewed..$REF"); do
    files=$(git diff-tree --no-commit-id --name-only --no-renames -r "$c" | sort)
    echo
    git log -1 --format='%h  %ad  %s' --date=short "$c"
    both=$(comm -12 <(printf '%s\n' "$files") <(printf '%s\n' "$ours"))
    while IFS= read -r f; do
        [ -n "$f" ] || continue
        note=""
        if grep -qxF -- "$f" <<< "$both"; then note="  ← SeekZilla 也改過，採用時可能衝突"; fi
        case "$f" in .github/workflows/*) note="  ← 官方的雲端建置腳本，不要採用（沒有 workflow 權限的 token 會無法推送）" ;; esac
        echo "    $f$note"
    done <<< "$files"
done
echo
echo "看內容：git show <編號>    採用：git cherry-pick -x <編號>    全部看過：$0 done"
