"""支援格式：副檔名分類（唯一一份）與網頁上傳框的格式群組"""




PDF_SUFFIXES = {".pdf"}
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff", ".webp"}
WORD_SUFFIXES = {".doc", ".docx", ".odt", ".rtf"}
PPT_SUFFIXES = {".ppt", ".pptx", ".odp"}
EXCEL_SUFFIXES = {".xls", ".xlsx", ".xlsm", ".ods"}
EMAIL_SUFFIXES = {".eml", ".msg"}
ARCHIVE_SUFFIXES = {".zip", ".7z", ".rar", ".tar", ".tgz", ".tbz2", ".tbz", ".txz", ".gz", ".bz2", ".xz"}
CONTAINER_SUFFIXES = EMAIL_SUFFIXES | ARCHIVE_SUFFIXES
HTML_SUFFIXES = {".html", ".htm", ".xhtml", ".mhtml", ".mht"}
TEXT_SUFFIXES = {".md", ".markdown", ".txt", ".text", ".qmd", ".rmd", ".adoc", ".asciidoc", ".asc",
                 ".tex", ".latex", ".csv", ".vtt", ".xml", ".nxml", ".xbrl"}
OTHER_DOCLING_SUFFIXES = {".epub", ".pages", ".key", ".numbers", ".afp", ".ebc", ".ebcdic"}
GENERIC_SUFFIXES = HTML_SUFFIXES | TEXT_SUFFIXES | OTHER_DOCLING_SUFFIXES
SUPPORTED = (PDF_SUFFIXES | IMAGE_SUFFIXES | WORD_SUFFIXES | PPT_SUFFIXES | EXCEL_SUFFIXES
             | EMAIL_SUFFIXES | ARCHIVE_SUFFIXES | GENERIC_SUFFIXES)
# 網頁上傳框顯示用（標籤, 副檔名）
FORMAT_GROUPS = [
    ("PDF", [".pdf"]), ("Word", [".doc", ".docx", ".odt", ".rtf"]), ("簡報", [".ppt", ".pptx", ".odp"]),
    ("Excel", [".xls", ".xlsx", ".xlsm", ".ods"]), ("郵件", [".eml", ".msg"]),
    ("壓縮檔", [".zip", ".7z", ".rar", ".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tar.xz", ".gz"]),
    ("圖片", sorted(IMAGE_SUFFIXES)), ("網頁", sorted(HTML_SUFFIXES)),
    ("文字", [".txt", ".md", ".csv", ".adoc", ".tex", ".vtt", ".xml"]),
    ("其他", [".epub", ".pages", ".key", ".numbers", ".afp", ".ebcdic"]),
]
