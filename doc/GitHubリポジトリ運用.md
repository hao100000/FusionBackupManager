# GitHub リポジトリの運用

## 正本と公開ミラー

| リポジトリ | 用途 |
| --- | --- |
| `Robomech-NHK/FusionBackupManager` | Private。共同開発の正本。 |
| `hao100000/FusionBackupManager` | Public。公開用ミラー。共同開発の変更を取り込み、公開できるものを反映する。 |

2026年12月10日の移行時に、個人側の `main` をコミットIDごと正本へ複製した。両リポジトリは `main` 1本、29コミット、タグなしで、先端は `ab8e5e711aca75d55bec2c6f2ace8c74544e3828` だった。公開ミラーへの反映は手元の Git で行う。

## リモート構成

```text
origin    https://github.com/Robomech-NHK/FusionBackupManager.git (fetch)
origin    https://github.com/Robomech-NHK/FusionBackupManager.git (push)
origin    https://github.com/hao100000/FusionBackupManager.git (push)
personal  https://github.com/hao100000/FusionBackupManager.git (fetch)
personal  https://github.com/hao100000/FusionBackupManager.git (push)
robomech  https://github.com/Robomech-NHK/FusionBackupManager.git (fetch)
robomech  https://github.com/Robomech-NHK/FusionBackupManager.git (push)
```

`main` の upstream は `origin/main`。`remote.pushDefault=origin` と `push.default=simple` をこのリポジトリに設定する。通常の `git push` はロボメカ、個人の順に接続する。

## 普段の操作

| やりたいこと | コマンド |
| --- | --- |
| ロボメカ側の更新を取得 | `git fetch` |
| ロボメカ側の更新を現在のブランチに取り込む | `git pull --ff-only` |
| 取り込んだ変更を両方へ反映する | `git push` |
| ロボメカ側にだけ作業ブランチを送る | `git push robomech HEAD:refs/heads/ブランチ名` |
| 個人側の `main` だけを更新する | `git push personal main` |
| それぞれの状態を個別に取得する | `git fetch robomech` / `git fetch personal` |

**引数なしの `git push` は Public 側にも送る。** ロボメカ側から取り込んだ変更を反映するときは、先に `git fetch personal` と `git log --oneline personal/main..HEAD` で公開されるコミットを確認し、内容も確認する。認証情報、内部資料、非公開の設計データを含む作業はロボメカ側だけに送る。公開対象の履歴に含まれた場合は、状況を確認して対応するまで公開側への push を保留する。

2つの push は順番に実行されるため、一方だけ成功する場合がある。失敗時は Git の出力でどちらが反映されたかを確認し、必要なら該当するリモートだけに再実行する。履歴が分岐している場合は、force push せず差分を確認する。

## 新しいPCで同じ構成を作る

次の手順はロボメカ側から新規クローンしたときに一度だけ実行する。両方へ送る担当者は、両リポジトリへの書き込み権限がある GitHub アカウントを使う。

```powershell
git clone https://github.com/Robomech-NHK/FusionBackupManager.git
Set-Location FusionBackupManager

git remote add robomech https://github.com/Robomech-NHK/FusionBackupManager.git
git remote add personal https://github.com/hao100000/FusionBackupManager.git
git remote set-url --add --push origin https://github.com/Robomech-NHK/FusionBackupManager.git
git remote set-url --add --push origin https://github.com/hao100000/FusionBackupManager.git
git config --local remote.pushDefault origin
git config --local push.default simple

git remote -v
git branch -vv
git push --dry-run
```

両リポジトリのブランチとタグの先端を比較するときは、`git ls-remote --heads --tags robomech` と `git ls-remote --heads --tags personal` を使う。
