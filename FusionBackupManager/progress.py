"""Human-readable progress without Fusion dependencies."""
PHASES = {
    'cloud_auth': 'APSの認証中（初回はブラウザーでログイン）',
    'cloud_formats': 'クラウドで利用できる保存形式を確認中',
    'cloud_queued': 'クラウドへF3Z生成を要求中',
    'cloud_wait': 'クラウドでF3Zを生成中（Stop Backupで待機を中断）',
    'cloud_download': 'クラウドからアーカイブをダウンロード中',
    'cloud_validate': 'アーカイブの構造・CRCを検証中',
    'preparing': 'バックアップを準備中',
    'enumerating': 'クラウドのファイルを列挙中',
    'listing_files': 'フォルダのファイル一覧を取得中（Fusion の応答待ち）',
    'listing_folders': 'サブフォルダ一覧を取得中（Fusion の応答待ち）',
    'file_metadata': 'ファイル情報を取得中',
    'references': '外部参照を調査中',
    'checking': '保存済みバックアップと差分・ハッシュを確認中',
    'opening': '保存済みの設計を開いています',
    'exporting': 'ローカルへ出力中（Fusion の処理完了待ち）',
    'downloading': 'クラウドからダウンロード中',
    'verifying': '出力ファイルのサイズ・SHA-256 を検証中',
    'publishing': '検証したファイルを正式な保存先へ配置中',
    'recording': 'バックアップ履歴を記録中',
    'closing': 'バックアップ用に開いた設計を閉じています',
    'skipped': '保存済みファイルは正常です。この形式はスキップ',
    'file_done': 'このファイルの処理が完了',
    'file_error': 'このファイルは失敗。次のファイルへ進みます',
    'finalizing': '参照先の保存状態を確認・結果を記録中',
}


class ProgressDisplay:
    """Skip redundant native UI writes; event tracing and cancellation stay untouched."""
    def __init__(self, dialog):
        self.dialog = dialog
        self.values = {}

    def update(self, counts, event, counters=False):
        values = {'message': progress_text(counts, event)}
        if counters:
            values.update(maximumValue=max(1, counts['total']) if counts.get('total_known')
                          else max(1, counts['completed'] + 1), progressValue=counts['completed'])
        for name, value in values.items():
            if self.values.get(name) != value:
                setattr(self.dialog, name, value)
                self.values[name] = value


def progress_text(counts, event):
    def clean(value):
        # ProgressDialog interprets %p, %v and %m even inside cloud names.
        return str(value or '—').replace('\r', ' ').replace('\n', ' ').replace('%', '％')
    phase = event.get('phase', 'preparing')
    heading = PHASES.get(phase, phase)
    scan = {'initial': '初回走査', 'difference': '全体差分確認'}.get(counts.get('scan_phase'))
    if scan:
        heading = scan + ' ／ ' + heading
    if phase in ('enumerating', 'references', 'listing_files', 'listing_folders', 'file_metadata') and 'discovered' in event:
        heading += f" ／ 発見済み {event['discovered']} 件（総数を確認中）"
    lines = [heading, 'プロジェクト: ' + clean(event.get('project')),
             'フォルダ: ' + clean(event.get('folder')),
             'ファイル: ' + clean(event.get('file'))]
    if event.get('project_total'):
        lines.append(f"対象プロジェクトの走査: {event.get('project_index', 0)} / {event['project_total']}")
    else:
        lines.append('形式: ' + clean(event.get('format')).upper())
    total = str(counts['total']) if counts.get('total_known') else '確認中'
    lines.append(f"完了 {counts.get('completed', 0)} / {total} 件 ｜ 今回保存 {counts.get('exported', 0)} ｜ スキップ {counts.get('skipped', 0)} ｜ エラー {counts.get('failed', 0)}")
    return '\n'.join(lines)
