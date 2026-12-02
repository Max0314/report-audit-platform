from pathlib import Path
import sys
import threading


ROOT = Path(__file__).resolve().parent
if (ROOT / "core" / "review.py").is_file():
    from .core.review import InputFile, ReviewError, expand_inputs, normalized, review_files, sha256
else:
    engine_root = ROOT.parent / "dingtalk_auditor"
    if not (engine_root / "auditor" / "review.py").is_file():
        raise RuntimeError("缺少审核引擎，请使用完整代码包，或在源码工作区保留同级dingtalk_auditor")
    sys.path.insert(0, str(engine_root))
    from auditor.review import InputFile, ReviewError, expand_inputs, normalized, review_files, sha256


PDF_LOCK = threading.RLock()
