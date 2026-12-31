"""Run in the optional OCR environment. Uses generated pixels and text only."""

from unittest.mock import patch
import numpy as np
import receipt_reader as reader


def test():
    sample = "202501021234567890001"
    assert reader.valid(sample)
    assert not reader.valid("202513321234567890001")
    assert not reader.valid(sample[:-1])
    box = [[0, 0], [110, 0], [110, 20], [0, 20]]
    photo = np.zeros((40, 160, 3), np.uint8)
    with patch.object(reader, "model") as model:
        model.return_value.return_value = ([(box, "单据号：" + sample, 0.97)], None)
        assert reader.scan(photo) == {"sn": sample}
        model.return_value.return_value = (
            [
                (box, "单据号：" + sample, 0.97),
                (box, "#BARCODE{" + sample[:-1] + "2}", 0.98),
            ],
            None,
        )
        assert "error" in reader.scan(photo)
        model.return_value.return_value = (
            [(box, "单据号：" + sample[:-1], 0.95)],
            None,
        )
        with patch.object(reader, "strip_reads", return_value=[]):
            assert "error" in reader.scan(photo)
        model.return_value.return_value = ([], None)
        assert "error" in reader.scan(photo)
    for raw in (b"bad", b"\xff\xd8" + b"0" * reader.LIMIT):
        try:
            reader.recognize(raw)
        except ValueError:
            continue
        raise AssertionError("invalid input was accepted")
    print("reader checks passed")


if __name__ == "__main__":
    test()
