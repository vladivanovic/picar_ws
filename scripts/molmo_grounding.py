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

NOTE (on-rig verified 2026-12-21): inference runs through a manual
greedy decode loop, not model.generate(). transformers 5.26 breaks
generate() for this remote-code model (its renamed cache contract drops
pixel_values before prefill -> "points in the prompt need an image or
video"; upstream validated generate() on 5.5.3). The model's own
grounding heads run inside forward() when handed a grounding_state, so
the loop below is a drop-in: same prompts, same decoded points, same
refusal behaviour.

NOTE (on-rig verified 2026-12-21): the prompt text is sent to the model
exactly as given, NOT wrapped in "Point to ...". Greedy decoding on
this checkpoint is phrase-sensitive: "the yellow mug" grounds at
(979, 30) while "Point to the yellow mug." refuses on the same image.
The bare form is the verified-good path; queries should be phrased as
referring expressions ("the yellow mug"), which matches how the ROS
/molmo/query interface is meant to be used anyway.
"""

import argparse
import io
import sys
import time

import torch

MODEL_ID = "allenai/Molmo3-4B"


def load_model(model_id=MODEL_ID):
    import transformers  # noqa: F401  (loaded before remote code imports)
    from transformers import AutoModelForImageTextToText, AutoProcessor

    processor = AutoProcessor.from_pretrained(model_id, trust_remote_code=True)
    model = AutoModelForImageTextToText.from_pretrained(
        model_id, trust_remote_code=True, dtype=torch.bfloat16
    ).cuda().eval()
    return processor, model


def _grounding_module(model):
    """The remote-code module holding Molmo3Grounding / Molmo3GroundingState."""
    return sys.modules[type(model).__module__]


def ground(processor, model, image, prompt, max_new_tokens=64):
    """Return a list of (label, x_px, y_px) points for `prompt` in `image`.

    `prompt` is a referring expression ("the yellow mug"); it is sent to
    the model verbatim (see the phrasing note in the module docstring).

    Empty list = the model refused / found nothing. That is a valid,
    expected answer during a search mission.

    Manual greedy loop over model.forward: transformers 5.26's generate()
    drops pixel_values for this remote-code model (see module docstring),
    while forward() + a Molmo3GroundingState runs the pointing heads
    natively and returns the same structure generate() used to produce.
    """
    modeling = _grounding_module(model)
    eos_ids = set()
    gen_eos = model.generation_config.eos_token_id
    if gen_eos is not None:
        eos_ids.update(gen_eos if isinstance(gen_eos, (list, tuple)) else [gen_eos])
    if processor.tokenizer.eos_token_id is not None:
        eos_ids.add(processor.tokenizer.eos_token_id)

    messages = [
        {
            "role": "user",
            "content": [
                {"type": "image"},
                {"type": "text", "text": prompt},
            ],
        }
    ]
    inputs = processor.apply_chat_template(
        messages, add_generation_prompt=True, tokenize=True,
        images=[image], return_tensors="pt",
    ).to(model.device)

    state = modeling.Molmo3GroundingState()
    cache = None
    generated = []
    cur = inputs
    for _ in range(max_new_tokens):
        kwargs = dict(**cur, use_cache=True, grounding_state=state)
        if cache is not None:
            kwargs["past_key_values"] = cache
        with torch.no_grad():
            out = model(**kwargs)
        if cache is None:
            cache = out.past_key_values
        next_id = out.logits[:, -1].argmax(-1, keepdim=True)
        generated.append(next_id)
        if int(next_id.item()) in eos_ids:
            break
        full_mask = torch.cat(
            [inputs["attention_mask"],
             torch.ones((1, len(generated)), dtype=torch.long, device=model.device)],
            dim=1)
        cur = {"input_ids": next_id, "attention_mask": full_mask}

    ids = (torch.cat(generated, dim=1) if generated
           else torch.zeros((1, 0), dtype=torch.long, device=model.device))
    if state.point_triples is None:
        grounding = modeling.Molmo3Grounding([], [], [])
    else:
        grounding = modeling.Molmo3Grounding(
            state.point_triples[0], state.mask_anchors[0],
            state.mask_scores[0], state.first_no_point[0])
    doc = processor.decode(ids[0].cpu(), grounding=grounding, images=[image])

    points = []
    for element in doc.get("multi_modal", []):
        if element.get("type") != "points":
            continue
        for coord in element.get("coordinates", []):
            points.append((element.get("label"), float(coord["x"]), float(coord["y"])))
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
