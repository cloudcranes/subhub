"""自动转存的改名留痕：复用库整理的 manifest 目录与回滚器。

一次转存可能先在保存后改名，再由 reorganize_show 搬季/改名；只有把这些操作
按顺序记下，出错时才能逆序恢复。manifest 在第一次真正记录操作时才落盘，
没有改名的转存不会留下空记录。
"""

class RenameManifest:
    def __init__(self, kind="auto_transfer", title="", category="", target="", job_id=0):
        self.kind = str(kind or "auto_transfer")
        self.title = str(title or target or "")
        self.category = str(category or "")
        self.target = str(target or "")
        self.job_id = int(job_id or 0)
        self.id = ""
        self.man = None

    def record(self, op, **kw):
        """记录一条改名/移动；首次调用时才创建 manifest 文件。"""
        from services import library_apply
        if self.man is None:
            self.id, self.man = library_apply.begin_manifest(
                kind=self.kind,
                title=self.title,
                items=[{"id": self.job_id, "current_name": self.target,
                        "category": self.category}],
                extra={"job_id": self.job_id, "target": self.target},
            )
        return library_apply.record_op(self.man, op, **kw)

    def finish(self, ok=True):
        """收尾；返回 manifest id（没有记录过操作则为空串）。"""
        if self.man is not None:
            from services import library_apply
            library_apply.finish_manifest(self.man, ok=ok)
        return self.id
