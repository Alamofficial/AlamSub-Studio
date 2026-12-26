import json
import struct
import sys

import numpy as np

from recognize import PaddleOcr


def main():
    model = PaddleOcr(gpu=True, adapter=int(sys.argv[1]))
    while True:
        header = sys.stdin.buffer.read(2)
        if len(header) != 2:
            return
        method, count = struct.unpack("<BB", header)
        images = []
        for _ in range(count):
            height, width = struct.unpack("<II", sys.stdin.buffer.read(8))
            image = np.frombuffer(sys.stdin.buffer.read(height * width), dtype=np.uint8)
            images.append(image.reshape(height, width))
        value = model.read(images) if method == 1 else model.boxes(images[0])
        print(json.dumps({"device": model.device, "value": value}), flush=True)


if __name__ == "__main__":
    main()
