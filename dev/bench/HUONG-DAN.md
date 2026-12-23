# Chạy so sánh decompiler trên thư mục dump của bạn

Lệnh này chỉ in ra con số. Nó không in tên script, không in mã nguồn và không gửi gì ra ngoài.
Mã giải ra được ghi tạm vào thư mục Temp rồi xóa ngay khi chạy xong.

Cần có: Python 3.11 trở lên (bản bạn đang dùng cho exporter là được).

1. Tải artifact `decompiler-bench-windows` từ lần chạy GitHub Actions mới nhất của workflow "Decompiler bench".
2. Giải nén vào một thư mục mới, ví dụ `D:\bench`.
3. Mở PowerShell trong `D:\bench`.
4. Chạy lệnh dưới, thay `<thư mục dump>` bằng thư mục chứa các file `.bin`:

```
python -I scripts\decompiler_bench.py dump --bin bin --luau-compile bin\luau\luau-compile.exe "<thư mục dump>" --md ket-qua.md
```

5. Gửi lại file `ket-qua.md`, hoặc dán bảng nó in ra.

Bảng có các cột:

- **output**: phần trăm script mà decompiler trả ra được mã.
- **compiles again**: phần trăm mã đó mà `luau-compile` dịch lại được (cú pháp hợp lệ).
- **with failure marker**: số script có chèn dấu báo lỗi trong mã.
- **crash / timeout**: số lần decompiler chết hoặc chạy quá 30 giây.

Nếu Windows Defender chặn một file `.exe` trong `bin`, bỏ qua decompiler đó. Lệnh vẫn chạy các cái còn lại.
