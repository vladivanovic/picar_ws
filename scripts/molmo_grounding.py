#!/usr/bin/env python3
"""Molmo 3 grounding for the PiCar -- the semantic layer on the AGX Orin.

Two modes:

  Standalone spike (no ROS, no car): test the model on a still image and
  measure latency. This is the first thing to run on the Orin.

      scripts/run_molmo.sh --image frame.jpg --prompt "the red mug"

  ROS 2 node: subscribes to the car's compressed camera stream, answers
  text queries with pointed pixel locations.

      /camera/image/compressed   sensor_msgs/CompressedImage  (in)
      /molmo/query               std_msgs/String              (in)
      /molmo/detections          vision_msgs/Detection2DArray (out)

  A query that finds nothing publishes an EMPTY Detection2DArray. That
  is a first-class result ("not in this frame"), not an error -- the
  mission node treats it as "keep exploring". Each detection carries the
  pointed pixel in bbox.center; bearing/range fusion with the lidar is
  the mission node's job, not this node's. Molmo returns no per-point
  confidence, so score is set to 1.0 for every point; use the model's
  refusal (empty result) as the confidence signal.

Model: allenai/Molmo3-4B, bf16, via transformers (NOT vLLM -- there is
no working vLLM install on this Orin, and at ~1 Hz query rates the
plain transformers path is fast enough for search missions).
"""

import argparse
import io
import sys
import time

MODEL_ID = "allenai/Molmo3-4B"


def load_model(model_id=MODEL_ID):
    import torch
    from transformers import AutoModelForImageTextToText, AutoProcessor

    processor = AutoProcessor.from_pretrained(model_id, trust_remote_code=True)
    model = AutoModelForImageTextToText.from_pretrained(
        model_id, trust_remote_code=True, dtype=torch.bfloat16
    ).cuda().eval()
    return processor, model


def ground(processor, model, image, prompt):
    """Return a list of (label, x_px, y_px) points for `prompt` in `image`.

    Empty list = the model refused / found nothing. That is a valid,
    expected answer during a search mission.
    """
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "image"},
                {"type": "text", "text": f"Point to {prompt}."},
            ],
        }
    ]
    inputs = processor.apply_chat_template(
        messages, add_generation_prompt=True, tokenize=True,
        return_dict=True, return_tensors="pt",
    ).to(model.device)
    output = model.generate(
        **inputs, max_new_tokens=64, do_sample=False,
        return_dict_in_generate=True,
    )
    generated_ids = output.sequences[:, inputs["input_ids"].shape[1]:]
    results = processor.post_process_grounding(
        generated_ids, output.grounding, inputs,
        target_sizes=[[(image.height, image.width)]],
    )
    points = []
    for element in results[0]:
        if element["type"] != "points":
            continue
        for x, y in element["points"].tolist():
            points.append((element["label"], float(x), float(y)))
    return points


def spike(image_path, prompt, model_id=MODEL_ID):
    from PIL import Image

    processor, model = load_model(model_id)
    image = Image.open(image_path).convert("RGB")
    # Warm-up call: first-ever inference includes kernel/JIT setup and
    # would poison the latency number (the Cosmos3-Edge load on this
    # Orin took ~36 s on its first call for the same reason).
    ground(processor, model, image, prompt)
    t0 = time.time()
    points = ground(processor, model, image, prompt)
    dt = time.time() - t0
    print(f"image: {image_path} ({image.width}x{image.height})")
    print(f"prompt: {prompt!r}")
    print(f"latency (warm): {dt:.2f} s")
    if points:
        for label, x, y in points:
            print(f"  FOUND {label}: x={x:.0f} y={y:.0f}")
    else:
        print("  NOT FOUND (empty result -- the model refused)")
    return 0


def run_node(model_id=MODEL_ID):
    import rclpy
    from PIL import Image
    from rclpy.node import Node
    from sensor_msgs.msg import CompressedImage
    from std_msgs.msg import String
    from vision_msgs.msg import Detection2D, Detection2DArray, ObjectHypothesisWithPose

    processor, model = load_model(model_id)

    class MolmoGroundingNode(Node):
        def __init__(self):
            super().__init__("molmo_grounding_node")
            self.latest_image = None
            self.busy = False
            self.create_subscription(
                CompressedImage, "/camera/image/compressed", self.on_image, 1)
            self.create_subscription(String, "/molmo/query", self.on_query, 10)
            self.pub = self.create_publisher(
                Detection2DArray, "/molmo/detections", 10)
            self.get_logger().info(
                f"Molmo grounding ready ({model_id}); "
                "send a target description on /molmo/query")

        def on_image(self, msg):
            try:
                self.latest_image = Image.open(
                    io.BytesIO(bytes(msg.data))).convert("RGB")
            except Exception as e:  # undecodable frame: keep the last good one
                self.get_logger().warn(f"bad camera frame: {e}")

        def on_query(self, msg):
            if self.busy:
                self.get_logger().warn("query dropped: inference in progress")
                return
            if self.latest_image is None:
                self.get_logger().warn("query dropped: no camera frame yet")
                return
            self.busy = True
            try:
                t0 = time.time()
                points = ground(processor, model, self.latest_image, msg.data)
                dt = time.time() - t0
                out = Detection2DArray()
                out.header.stamp = self.get_clock().now().to_msg()
                out.header.frame_id = "camera_link"
                for label, x, y in points:
                    det = Detection2D()
                    det.header = out.header
                    det.bbox.center.position.x = x
                    det.bbox.center.position.y = y
                    hyp = ObjectHypothesisWithPose()
                    hyp.hypothesis.class_id = label
                    hyp.hypothesis.score = 1.0  # Molmo gives no per-point score
                    det.results.append(hyp)
                    out.detections.append(det)
                self.pub.publish(out)
                self.get_logger().info(
                    f"query {msg.data!r}: {len(points)} point(s) in {dt:.2f} s")
            finally:
                self.busy = False

    rclpy.init()
    node = MolmoGroundingNode()
    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
    finally:
        node.destroy_node()
        rclpy.shutdown()
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--image", help="still image path (standalone spike mode)")
    ap.add_argument("--prompt", default="the red mug",
                    help="what to point at (spike mode)")
    ap.add_argument("--model", default=MODEL_ID)
    args = ap.parse_args()
    if args.image:
        return spike(args.image, args.prompt, args.model)
    return run_node(args.model)


if __name__ == "__main__":
    sys.exit(main())
