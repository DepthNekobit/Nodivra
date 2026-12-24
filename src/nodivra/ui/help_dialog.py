"""検索構文ヘルプ。外部 HTML に依存せずアプリ内に持つ。

モードレス（`.show()`）で開く。ヘルプを見ながら索引更新や検索を
続けられるようにするため（`.exec()` はモーダルループへ入り本体を止める）。
"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog, QHBoxLayout, QListWidget, QSplitter, QTextBrowser, QVBoxLayout

# 章ごとに (アンカー名, 見出し, 本文HTML) を並べる。
# 本文は <a name="..."> を持つ章単位の断片で、QTextBrowser.scrollToAnchor() で
# ジャンプする。QTextBrowser は QSS/CSS のサブセットしか解釈しないため、
# 表と見出し中心の構成にする（flexbox/grid 相当のレイアウトはできない）。
_CHAPTERS: tuple[tuple[str, str, str], ...] = (
    (
        "intro",
        "はじめに",
        """
<a name="intro"></a>
<h2>はじめに</h2>
<p>Nodivra は、登録したフォルダの中からファイル名・フォルダ名・ファイルの中身を
検索するツールです。大きく分けて2つの検索方法があります。</p>
<table cellpadding="6">
  <tr><th align="left">方法</th><th align="left">特徴</th></tr>
  <tr><td><b>ライブ走査</b></td><td>準備不要。ボタンを押した瞬間にその場でフォルダを
      走査します。ファイル名・フォルダ名の検索だけに使えます。</td></tr>
  <tr><td><b>インデックス検索</b></td><td>事前に「インデックス更新」でデータベースを
      作成しておくと、名前検索も内容検索も瞬時に返ります。フォルダの中身が変わった
      ときは再度インデックス更新が必要です。</td></tr>
</table>
<p>画面上部が検索バー（名前検索欄・対象選択・エンジン選択・内容検索欄）、
左がサイドバー（フォルダ / インデックス / フィルタ / タグの4タブ）、
右が検索結果の一覧とスニペット（内容検索でヒットした周辺文章）です。</p>
<p>まずはサイドバーの「フォルダ」タブで検索したいフォルダを追加し、
内容検索や瞬時な名前検索を使いたい場合は「インデックス」タブで
「インデックス更新」を実行してください。</p>
""",
    ),
    (
        "syntax",
        "検索構文",
        """
<a name="syntax"></a>
<h2>検索構文</h2>
<p>スペース区切りは AND として扱われます。大文字・小文字は区別しません。</p>
<table cellpadding="6">
  <tr><th align="left">書き方</th><th align="left">意味</th></tr>
  <tr><td><code>report 2024</code></td><td>両方を含む (AND)</td></tr>
  <tr><td><code>png OR jpg</code>／<code>png | jpg</code></td><td>どちらかを含む</td></tr>
  <tr><td><code>NOT draft</code>／<code>!draft</code>／<code>-draft</code></td><td>含まない</td></tr>
  <tr><td><code>a XOR b</code>／<code>a ^ b</code></td><td>どちらか一方だけ</td></tr>
  <tr><td><code>(a OR b) AND c</code></td><td>括弧でグループ化</td></tr>
  <tr><td><code>"A OR B"</code></td><td>クォート内は演算子でなく文字列</td></tr>
</table>
""",
    ),
    (
        "modes",
        "名前検索と内容検索",
        """
<a name="modes"></a>
<h2>名前検索と内容検索</h2>
<ul>
  <li><b>名前検索</b>（左の入力欄） — ファイル名・フォルダ名を検索。
      隣の選択欄で対象を「ファイル名 / フォルダ名 / 両方」から選べます。<br>
      エンジンが「ライブ走査」ならインデックス不要で今すぐ使えます。
      「インデックス」なら事前に作成したインデックスから瞬時に返します。<br>
      全角/半角・大文字/小文字は同一視されます（例: <code>ＲＥＰＯＲＴ</code> = <code>report</code>）。</li>
  <li><b>内容検索</b>（右の入力欄） — ファイルの中身を検索。インデックスの作成が必要で、
      未作成のうちは入力欄が無効になります
      （サイドバー「インデックス」タブの「インデックス更新」で作成）。<br>
      2文字以下の語を単独で使うと全文走査になるため、大きなインデックスでは
      時間がかかることがあります（3文字以上の語との組み合わせを推奨）。</li>
  <li><b>両方に入力した場合</b> — 名前条件と内容条件の<b>両方</b>を満たすファイルだけが
      結果に残ります（AND）。片方だけの入力ならこれまでどおりです。</li>
</ul>
""",
    ),
    (
        "extensions",
        "拡張子フィルタと内容検索",
        """
<a name="extensions"></a>
<h2>拡張子フィルタと内容検索の対応可否</h2>
<p>拡張子フィルタのボタンは<b>名前検索</b>ではすべて機能します。
一方で<b>内容検索</b>（ファイルの中身を検索）は、対応する形式のファイルからしか
文字を取り出せません。非対応の拡張子を選んでも名前検索には使えますが、
内容検索では該当ファイルがヒットしません。</p>
<table cellpadding="6">
  <tr><th align="left">分類</th><th align="left">拡張子の例</th><th align="left">内容検索</th></tr>
  <tr><td>プレーンテキスト</td><td>txt, md, csv, json, py, js, html, css, sql, yaml, ini, log ほか</td>
      <td>対応</td></tr>
  <tr><td>ソースコード</td><td>COBOL(cob, cbl, cpy), C/C++(c, cpp, h, hpp),
      C#(cs), Java(java) ほか主要言語</td><td>対応</td></tr>
  <tr><td>Office (OOXML)</td><td>docx, xlsx, pptx</td><td>対応</td></tr>
  <tr><td>PDF</td><td>pdf</td><td>対応</td></tr>
  <tr><td>旧 Office (バイナリ)</td><td>doc, xls, ppt</td><td>非対応（名前検索のみ）</td></tr>
  <tr><td>OpenDocument</td><td>odt, ods, odp</td><td>非対応（名前検索のみ）</td></tr>
  <tr><td>その他</td><td>rtf・画像・音声・動画・書庫 など</td><td>非対応（名前検索のみ）</td></tr>
</table>
<p><small>※ COBOL は CP932 / Unicode で保存されたファイルに対応しています。
EBCDIC で保存された COBOL ソースは対象外です。</small></p>
""",
    ),
    (
        "sidebar",
        "サイドバー",
        """
<a name="sidebar"></a>
<h2>サイドバー</h2>
<ul>
  <li><b>フォルダ</b>タブ — 検索対象フォルダの追加・削除。チェックで対象の切替、
      「すべて有効 / すべて解除」で一括切替ができます。
      一覧は表示名とフルパス（長い場合は中央省略）の2行表示です。
      「名前・パスを編集」（または項目のダブルクリック）で表示名を付けたり
      パスを変更でき、カーソルを合わせるとフルパスがツールチップで出ます。</li>
  <li><b>インデックス</b>タブ — インデックスの作成・更新・中止と進捗表示。
      走査・差分確認・DB反映・内容索引・タグ補完・DB最適化・索引削除・索引移動は
      それぞれ専用の進捗バーで表示されます。2回目以降の更新は差分方式で、
      変更分だけを処理します。走査中に中断した場合は前回のインデックスが
      そのまま残り、内容抽出中の中断は処理済み分を保持して次回続きから進みます。<br>
      「DB を最適化」で全文インデックスの統合・断片化解消・空き領域の回収を行い、
      DB サイズを縮小できます。現在の DB サイズも表示されます。SQLite は VACUUM の
      内部進捗率を返さないため、表示は処理段階ごとの案内です。<br>
      「存在しない項目の索引を削除」は、実ファイル・実フォルダが無くなった
      索引行だけを検出して削除します（実ファイルは一切変更しません）。
      USB・ネットワークドライブが一時的に見えないだけのフォルダは対象から
      自動的に除外され、実行の途中で見えなくなった場合もその時点で打ち切ります。
      実行前に必ず削除件数を確認でき、確認した件数より多く見つかったときは
      削除せずに中止します。<br>
      <small>この2つは目的が異なります —
      「DB を最適化」は<b>索引の中身は変えず</b>断片化解消と空き領域回収でDBを
      小さくする操作、「存在しない項目の索引を削除」は<b>実体が消えた索引行だけ</b>を
      間引く操作です。両方使うと、まず不要な行を削除してから最適化するのが効率的です。</small></li>
  <li><b>フィルタ</b>タブ — 拡張子フィルタ（例: <code>txt, md, pdf</code>）とプリセット。</li>
  <li><b>タグ</b>タブ — 拡張子から自動付与されたタグの一覧と、タグによる絞り込み
      （インデックス検索時のみ）。</li>
</ul>
""",
    ),
    (
        "incomplete",
        "内容索引が未完了のとき",
        """
<a name="incomplete"></a>
<h2>内容索引が未完了のとき</h2>
<p>内容検索の結果に、内容索引が未完了のファイルが含まれる検索対象があると、
検索バーの下にクリック可能な案内リンクが出ます（ツールメニューの
「内容索引の未完了一覧...」からもいつでも開けます）。開くと、未完了の理由ごとに
3つのタブへ分類された一覧が表示されます。</p>
<table cellpadding="6">
  <tr><th align="left">分類</th><th align="left">意味</th></tr>
  <tr><td>読み取れなかった（FAILED）</td>
      <td>抽出に失敗しました（破損・読み取り不可・タイムアウトなど）。</td></tr>
  <tr><td>先頭のみ索引済み（TRUNCATED）</td>
      <td>サイズ上限のため先頭部分だけ索引されています。全文は未索引です。</td></tr>
  <tr><td>対象外（SKIPPED）</td>
      <td>内容索引の対象外の拡張子、またはサイズ上限を超えています。</td></tr>
</table>
<p>一覧の各行はダブルクリックまたは右クリックで開く・フォルダ表示ができ、
CSV へも出力できます。名前検索は内容索引の完了状況に関係なく常に使えます。</p>
""",
    ),
    (
        "performance",
        "性能プロファイル",
        """
<a name="performance"></a>
<h2>性能プロファイル</h2>
<p>設定ダイアログの「性能プロファイル」で、走査・内容抽出・ライブ検索の
並列数やファイルサイズ上限などをまとめて選べます。</p>
<table cellpadding="6">
  <tr><th align="left">プロファイル</th><th align="left">想定環境</th></tr>
  <tr><td>小規模 / 省メモリ</td><td>非力な端末や、負荷を抑えたい場合。</td></tr>
  <tr><td>標準</td><td>一般的な端末向けの既定値。</td></tr>
  <tr><td>大規模 / 高性能PC</td><td>CPU・メモリに余裕がある端末向け。</td></tr>
  <tr><td>このPCに合わせて提案</td>
      <td>起動時に CPU コア数と搭載メモリから毎回自動計算します
      （保存された数値は使わず、端末ごとに再計算されます）。</td></tr>
  <tr><td>カスタム</td>
      <td>いずれかのスピンボックスを直接編集すると自動的にこの表示へ切り替わり、
      以後はプリセットに追従しません。</td></tr>
</table>
<p>数値を大きくするほど処理は速くなり得ますが、CPU・メモリ・ディスクI/Oへの
負荷も増えます。動作が重く感じる場合は「小規模 / 省メモリ」を試してください。</p>
""",
    ),
    (
        "log",
        "困ったときは",
        """
<a name="log"></a>
<h2>困ったときは</h2>
<p>エラーが発生した場合や、動作が想定と違う場合はログを確認してください。
ヘルプメニューの「ログフォルダを開く」から開けます。</p>
<ul>
  <li>通常は <code>%APPDATA%\\Nodivra\\log</code> に保存されます。</li>
  <li>exe から起動した場合（配布版）は、exe と同じ場所にある
      <code>_internal\\log</code> に保存されます。</li>
  <li>いずれの場所にも書き込めない場合は、一時フォルダ
      （<code>%TEMP%\\Nodivra\\log</code>）へ切り替わり、起動時に警告が表示されます。</li>
</ul>
<h3>よくある症状</h3>
<table cellpadding="6">
  <tr><th align="left">症状</th><th align="left">確認すること</th></tr>
  <tr><td>内容検索欄が入力できない（灰色）</td>
      <td>インデックスがまだ作成されていません。サイドバー「インデックス」タブで
      「インデックス更新」を実行してください。</td></tr>
  <tr><td>検索を開始できず「未索引の検索フォルダがあります」と出る</td>
      <td>エンジンを「ライブ走査」に切り替えるか、対象フォルダのインデックス更新を
      実行してください。</td></tr>
  <tr><td>ファイルの中身を検索してもヒットしない</td>
      <td><a href="#extensions">対応拡張子の表</a>を確認するか、
      <a href="#incomplete">内容索引の未完了一覧</a>で該当ファイルの状態を確認してください。</td></tr>
  <tr><td>タグによる絞り込みが効かない</td>
      <td>タグ絞り込みはインデックス検索のときだけ使えます。</td></tr>
</table>
""",
    ),
    (
        "tips",
        "ヒント",
        """
<a name="tips"></a>
<h2>ヒント</h2>
<ul>
  <li>行をダブルクリックでファイルを開き、右クリックでフォルダ表示やパスコピーができます。</li>
  <li>インデックス更新は差分方式です。2回目以降は変更分だけ処理されます。
      走査中に中断した場合は前回のインデックスがそのまま残り、
      内容抽出中の中断は処理済み分を保持して次回続きから進みます。</li>
  <li>Esc で実行中の検索を中止できます。</li>
  <li>このヘルプは閉じずに開いたまま、索引更新や検索など本体の操作を続けられます。</li>
</ul>
""",
    ),
)

# QTextBrowser が解釈できる CSS サブセット。アプリのテーマ（ui/theme.py）と
# 見た目を大きく乖離させないための最小限の配色のみ指定する。
# ダーク/ライトどちらでも読めるよう、背景に依存しない濃さの罫線色にする。
_STYLE = """
<style>
body { font-size: 10.5pt; }
h2 { margin-top: 0.4em; }
table { border-collapse: collapse; }
th, td { border: 1px solid palette(mid); padding: 4px 8px; }
code { background-color: palette(alternate-base); padding: 1px 4px; }
</style>
"""


def _full_html() -> str:
    body = "".join(chapter_html for _anchor, _title, chapter_html in _CHAPTERS)
    return _STYLE + body


class HelpDialog(QDialog):
    """モードレスなヘルプ。左のサイドメニューから章へジャンプする。"""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("ヘルプ")
        self.setWindowFlag(Qt.WindowType.WindowContextHelpButtonHint, False)
        self.resize(760, 560)

        self._toc = QListWidget()
        self._toc.setMaximumWidth(180)
        for anchor, title, _html in _CHAPTERS:
            item_index = self._toc.count()
            self._toc.addItem(title)
            self._toc.item(item_index).setData(Qt.ItemDataRole.UserRole, anchor)
        self._toc.currentRowChanged.connect(self._jump_to_chapter)

        self._browser = QTextBrowser()
        self._browser.setOpenExternalLinks(False)
        self._browser.setHtml(_full_html())

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.addWidget(self._toc)
        splitter.addWidget(self._browser)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)

        layout = QVBoxLayout(self)
        inner = QHBoxLayout()
        inner.addWidget(splitter)
        layout.addLayout(inner)

        self._toc.setCurrentRow(0)

    def _jump_to_chapter(self, row: int) -> None:
        item = self._toc.item(row)
        if item is None:
            return
        anchor = item.data(Qt.ItemDataRole.UserRole)
        if anchor:
            self._browser.scrollToAnchor(anchor)
