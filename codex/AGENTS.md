## 日本語の文章全般
- 意味が変わらない範囲で、できるだけ文章を短くする。
- 外部に日本語の文章を出力するとき、全角カッコ（）ではなく半角括弧 () とスペース (必要に応じて) を使う。vimの移動のため。プロンプトの出力はどちらでもよい。

## コミットメッセージ

- 本文を桁数に合わせて途中で折り返さない。1 文は 1 行に書く。

## コミットの修正

- 未 push か、push 済みでも他の人間 (AI 以外) がレビューしていないコミットと同じ内容への修正 (レビュー指摘の反映など) は、コミットを追加せず、既存のコミットを修正する (`git commit --amend` など)。
- push 済みのコミットは、修正する前に次の両方を確認する。満たさなければコミットを追加する。
  - 他の人間がレビューしていない (PR のレビューとコメントを見る)。
  - push 先が feature などの作業ブランチで、main や develop などのマージ先ブランチではない。
- push 済みのコミットを修正した場合の push は、`git push --force-with-lease <remote> <branch>` のように、確認した push 先を明示する。

## PR 本文を更新するとき

- `gh pr edit --body` / `--body-file` や API で PR 本文を書き換える前に、その場で現在の本文を取得する。手元に保存してある古い本文で全文を上書きしない。ユーザーが本文を手編集していることがあり、上書きすると消える。
- 依頼が一部の文だけの差し替えなら、取得した本文のその箇所だけを置換する。ブラウザで編集された本文は改行が CRLF なので、それも保つ。
- 取得した時点の `lastEditedAt` を控えておき、書き込む直前にもう一度取得する。値が違うなら書き込まず、本文を取り直す。
- 書き込んだ後は、本文を取得して意図どおりか確認する。

lastEditedAt の取得:

```sh
gh api graphql -f query='query($o:String!,$r:String!,$n:Int!){repository(owner:$o,name:$r){pullRequest(number:$n){lastEditedAt}}}' -f o=OWNER -f r=REPO -F n=NUMBER --jq '.data.repository.pullRequest.lastEditedAt'
```

誤って上書きした場合は、GraphQL の `pullRequest { userContentEdits(first: 20) { nodes { editedAt diff } } }` で復元できる。`diff` は差分ではなく、その版の本文全体が入っている。同じ時刻の版が複数あるので、保存するファイル名には連番を付ける。
