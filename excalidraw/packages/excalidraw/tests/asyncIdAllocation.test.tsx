import React from "react";
import { vi } from "vitest";

import { KEYS } from "@excalidraw/common";
import {
  CaptureUpdateAction,
  newElementWith,
  setElementIdAllocator,
} from "@excalidraw/element";

import type {
  ExcalidrawFreeDrawElement,
  ExcalidrawLinearElement,
} from "@excalidraw/element/types";

import { actionWrapTextInContainer } from "../actions/actionBoundText";
import { actionDuplicateSelection } from "../actions/actionDuplicateSelection";
import { actionWrapSelectionInFrame } from "../actions/actionFrame";
import { Excalidraw } from "../index";

import { API } from "./helpers/api";
import { UI } from "./helpers/ui";
import {
  act,
  fireEvent,
  flushPendingAppOperations,
  render,
  unmountComponent,
} from "./test-utils";

const { h } = window;

type Deferred<T> = {
  promise: Promise<T>;
  resolve: (value: T) => void;
  reject: (reason?: unknown) => void;
};

const createDeferred = <T,>(): Deferred<T> => {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
};

describe("async element ID allocation during interactions", () => {
  afterEach(() => {
    setElementIdAllocator(null);
    vi.restoreAllMocks();
  });

  describe("delayed ID allocation", () => {
    it("queues pointermove and pointerup during delayed drag-create and finalizes cleanly", async () => {
      const { container } = await render(<Excalidraw />);
      const canvas = container.querySelector("canvas.interactive")!;

      const deferred = createDeferred<string>();
      setElementIdAllocator(() => deferred.promise);

      UI.clickTool("rectangle");

      // Complete an entire down -> move -> up gesture BEFORE the ID resolves
      fireEvent.pointerDown(canvas, { clientX: 30, clientY: 20 });
      fireEvent.pointerMove(canvas, { clientX: 100, clientY: 110 });
      fireEvent.pointerUp(canvas, { clientX: 100, clientY: 110 });

      // Nothing committed yet while allocation is still in flight
      expect(h.elements.length).toBe(0);

      // Resolve the delayed ID allocation
      await act(async () => {
        deferred.resolve("delayed-rect-1");
        await h.app.waitForPendingOperations();
      });

      expect(h.elements.length).toBe(1);
      expect(h.elements[0].id).toBe("delayed-rect-1");
      expect(h.elements[0].type).toBe("rectangle");
      expect(h.elements[0].x).toBe(30);
      expect(h.elements[0].y).toBe(20);
      expect(h.elements[0].width).toBe(70);
      expect(h.elements[0].height).toBe(90);
      expect(h.state.newElement).toBeNull();
      expect(h.state.activeTool.type).toBe("selection");

      // Subsequent pointer moves must not resize the finalized element (listeners detached)
      fireEvent.pointerMove(canvas, { clientX: 300, clientY: 300 });
      await flushPendingAppOperations();
      expect(h.elements[0].width).toBe(70);
      expect(h.elements[0].height).toBe(90);
    });

    it("preserves intermediate freedraw points queued during delayed allocation", async () => {
      const { container } = await render(<Excalidraw />);
      const canvas = container.querySelector("canvas.interactive")!;

      const deferred = createDeferred<string>();
      setElementIdAllocator(() => deferred.promise);

      UI.clickTool("freedraw");

      fireEvent.pointerDown(canvas, { clientX: 10, clientY: 10 });
      fireEvent.pointerMove(canvas, { clientX: 20, clientY: 30 });
      fireEvent.pointerMove(canvas, { clientX: 40, clientY: 50 });
      fireEvent.pointerUp(canvas, { clientX: 60, clientY: 70 });

      expect(h.elements.length).toBe(0);

      await act(async () => {
        deferred.resolve("delayed-freedraw-1");
        await h.app.waitForPendingOperations();
      });

      expect(h.elements.length).toBe(1);
      const freedraw = h.elements[0] as ExcalidrawFreeDrawElement;
      expect(freedraw.id).toBe("delayed-freedraw-1");
      expect(freedraw.type).toBe("freedraw");
      expect(freedraw.points.length).toBeGreaterThanOrEqual(4);
      expect(h.state.newElement).toBeNull();
    });

    it("ignores a stale delayed allocation superseded by a newer pointerDown", async () => {
      const { container } = await render(<Excalidraw />);
      const canvas = container.querySelector("canvas.interactive")!;

      const first = createDeferred<string>();
      const second = createDeferred<string>();
      let callCount = 0;
      setElementIdAllocator(() => {
        callCount += 1;
        return callCount === 1 ? first.promise : second.promise;
      });

      UI.clickTool("rectangle");

      // First pointerDown starts delayed allocation #1
      fireEvent.pointerDown(canvas, { clientX: 10, clientY: 10 });

      // Before #1 resolves, a second pointerDown starts delayed allocation #2
      fireEvent.pointerDown(canvas, { clientX: 50, clientY: 50 });
      fireEvent.pointerMove(canvas, { clientX: 120, clientY: 140 });
      fireEvent.pointerUp(canvas, { clientX: 120, clientY: 140 });

      // Resolve #2 first, then the stale #1
      await act(async () => {
        second.resolve("second-rect");
        first.resolve("stale-first-rect");
        await h.app.waitForPendingOperations();
      });

      expect(h.elements.length).toBe(1);
      expect(h.elements[0].id).toBe("second-rect");
      expect(h.elements[0].x).toBe(50);
      expect(h.elements[0].y).toBe(50);
      expect(h.elements[0].width).toBe(70);
      expect(h.elements[0].height).toBe(90);
    });

    it("handles delayed alt-drag duplication and completes drag cleanly on pointerUp", async () => {
      const { container } = await render(<Excalidraw />);
      const canvas = container.querySelector("canvas.interactive")!;

      const rect = await API.createElement({
        type: "rectangle",
        x: 20,
        y: 20,
        width: 80,
        height: 80,
      });
      API.setElements([rect]);
      API.setSelectedElements([rect]);

      const dupDeferred = createDeferred<string>();
      const selDeferred = createDeferred<string>();
      let calls = 0;
      setElementIdAllocator(() => {
        calls += 1;
        // First allocation is selection box on pointerDown, second is duplicateElement on alt-drag
        return calls === 1 ? selDeferred.promise : dupDeferred.promise;
      });

      fireEvent.pointerDown(canvas, { clientX: 50, clientY: 50 });
      await act(async () => {
        selDeferred.resolve("sel-box-1");
        await h.app.waitForPendingOperations();
      });

      fireEvent.pointerMove(canvas, {
        clientX: 70,
        clientY: 70,
        altKey: true,
      });
      fireEvent.pointerMove(canvas, {
        clientX: 110,
        clientY: 120,
        altKey: true,
      });
      fireEvent.pointerUp(canvas, { clientX: 110, clientY: 120 });

      await act(async () => {
        dupDeferred.resolve("alt-dup-1");
        await h.app.waitForPendingOperations();
      });

      expect(h.elements.length).toBe(2);
      expect(h.elements.some((el) => el.id === "alt-dup-1")).toBe(true);
      expect(h.state.selectedElementsAreBeingDragged).toBe(false);
    });

    it("safely ignores a delayed allocation that resolves after unmount", async () => {
      const { container } = await render(<Excalidraw />);
      const canvas = container.querySelector("canvas.interactive")!;

      const deferred = createDeferred<string>();
      setElementIdAllocator(() => deferred.promise);

      UI.clickTool("rectangle");
      fireEvent.pointerDown(canvas, { clientX: 20, clientY: 20 });

      unmountComponent();

      await act(async () => {
        deferred.resolve("late-after-unmount");
        await Promise.resolve();
      });
    });
  });

  describe("failed ID allocation", () => {
    it("recovers cleanly on pointerDown failure without leaving stuck drag state or dangling listeners", async () => {
      const consoleErrorSpy = vi
        .spyOn(console, "error")
        .mockImplementation(() => {});

      const { container } = await render(<Excalidraw />);
      const canvas = container.querySelector("canvas.interactive")!;

      setElementIdAllocator(async () => {
        throw new Error("ID allocator unavailable");
      });

      UI.clickTool("rectangle");

      fireEvent.pointerDown(canvas, { clientX: 30, clientY: 20 });
      fireEvent.pointerMove(canvas, { clientX: 90, clientY: 80 });
      fireEvent.pointerUp(canvas, { clientX: 90, clientY: 80 });
      await flushPendingAppOperations();

      expect(h.elements.length).toBe(0);
      expect(h.state.newElement).toBeNull();
      expect(h.state.selectionElement).toBeNull();
      expect(h.state.cursorButton).toBe("up");
      expect(h.state.errorMessage).toBe("ID allocator unavailable");
      expect(consoleErrorSpy).toHaveBeenCalled();

      // Recovery: restore default allocator and draw a rectangle normally
      setElementIdAllocator(null);
      act(() => {
        h.setState({ errorMessage: null });
      });

      const created = await UI.createElement("rectangle", {
        x: 10,
        y: 10,
        width: 50,
        height: 40,
      });
      expect(h.elements.length).toBe(1);
      expect(created.width).toBe(50);
      expect(created.height).toBe(40);
    });

    it("handles failed ID allocation in async actions without unhandled rejections", async () => {
      const consoleErrorSpy = vi
        .spyOn(console, "error")
        .mockImplementation(() => {});

      await render(<Excalidraw />);
      const rect = await API.createElement({
        type: "rectangle",
        x: 0,
        y: 0,
        width: 100,
        height: 100,
      });
      API.setElements([rect]);
      API.setSelectedElements([rect]);

      setElementIdAllocator(async () => {
        throw new Error("Action allocation failed");
      });

      await API.executeAction(actionDuplicateSelection);
      expect(h.elements.length).toBe(1);
      expect(h.state.errorMessage).toBe("Action allocation failed");

      act(() => {
        h.setState({ errorMessage: null });
      });

      await API.executeAction(actionWrapSelectionInFrame);
      expect(h.elements.length).toBe(1);
      expect(h.state.errorMessage).toBe("Action allocation failed");
      expect(consoleErrorSpy).toHaveBeenCalled();
    });

    it("handles failed ID allocation during alt-drag duplication without corrupting the scene", async () => {
      const consoleErrorSpy = vi
        .spyOn(console, "error")
        .mockImplementation(() => {});

      const { container } = await render(<Excalidraw />);
      const canvas = container.querySelector("canvas.interactive")!;

      const rect = await API.createElement({
        type: "rectangle",
        x: 20,
        y: 20,
        width: 80,
        height: 80,
      });
      API.setElements([rect]);
      API.setSelectedElements([rect]);

      let calls = 0;
      setElementIdAllocator(async () => {
        calls += 1;
        if (calls === 1) {
          return "sel-box-ok";
        }
        throw new Error("Alt-drag allocation failed");
      });

      fireEvent.pointerDown(canvas, { clientX: 50, clientY: 50 });
      await flushPendingAppOperations();
      fireEvent.pointerMove(canvas, {
        clientX: 90,
        clientY: 90,
        altKey: true,
      });
      fireEvent.pointerUp(canvas, { clientX: 90, clientY: 90 });
      await flushPendingAppOperations();

      expect(h.elements.length).toBe(1);
      expect(h.state.selectedElementsAreBeingDragged).toBe(false);
      expect(h.state.errorMessage).toBe("Alt-drag allocation failed");
      expect(consoleErrorSpy).toHaveBeenCalled();
    });
  });

  describe("concurrency during pending ID allocation", () => {
    it("pressing Escape mid-drag while allocation is pending cancels the element cleanly", async () => {
      const { container } = await render(
        <Excalidraw handleKeyboardGlobally={true} />,
      );
      const canvas = container.querySelector("canvas.interactive")!;

      const deferred = createDeferred<string>();
      setElementIdAllocator(() => deferred.promise);

      UI.clickTool("rectangle");
      fireEvent.pointerDown(canvas, { clientX: 30, clientY: 20 });
      fireEvent.pointerMove(canvas, { clientX: 100, clientY: 100 });
      fireEvent.keyDown(document, { key: KEYS.ESCAPE });
      fireEvent.pointerUp(canvas, { clientX: 100, clientY: 100 });

      await act(async () => {
        deferred.resolve("cancelled-rect-1");
        await h.app.waitForPendingOperations();
      });

      expect(h.elements.length).toBe(0);
      expect(h.state.newElement).toBeNull();
      expect(h.state.selectionElement).toBeNull();
      expect(h.state.cursorButton).toBe("up");
      expect(h.state.activeTool.type).toBe("selection");

      // Subsequent drawing works normally
      setElementIdAllocator(null);
      const created = await UI.createElement("rectangle", {
        x: 10,
        y: 10,
        width: 40,
        height: 30,
      });
      expect(h.elements.length).toBe(1);
      expect(created.width).toBe(40);
      expect(created.height).toBe(30);
    });

    it("pressing Escape while text allocation is pending prevents WYSIWYG from opening", async () => {
      const { container } = await render(
        <Excalidraw handleKeyboardGlobally={true} />,
      );
      const canvas = container.querySelector("canvas.interactive")!;

      const deferred = createDeferred<string>();
      setElementIdAllocator(() => deferred.promise);

      UI.clickTool("text");
      fireEvent.pointerDown(canvas, { clientX: 50, clientY: 50 });
      fireEvent.keyDown(document, { key: KEYS.ESCAPE });
      fireEvent.pointerUp(canvas, { clientX: 50, clientY: 50 });

      await act(async () => {
        deferred.resolve("cancelled-text-1");
        await h.app.waitForPendingOperations();
      });

      expect(h.elements.length).toBe(0);
      expect(h.state.editingTextElement).toBeNull();
      expect(document.querySelector(".excalidraw-wysiwyg")).toBeNull();
      expect(h.state.activeTool.type).toBe("selection");
    });

    it("pressing Escape after pointerUp of a multi-point arrow while allocation is pending does not leave stuck multiElement", async () => {
      const { container } = await render(
        <Excalidraw handleKeyboardGlobally={true} />,
      );
      const canvas = container.querySelector("canvas.interactive")!;

      const deferred = createDeferred<string>();
      setElementIdAllocator(() => deferred.promise);

      UI.clickTool("arrow");
      fireEvent.pointerDown(canvas, { clientX: 30, clientY: 30 });
      fireEvent.pointerUp(canvas, { clientX: 30, clientY: 30 });
      fireEvent.keyDown(document, { key: KEYS.ESCAPE });

      await act(async () => {
        deferred.resolve("cancelled-arrow-1");
        await h.app.waitForPendingOperations();
      });

      expect(h.state.multiElement).toBeNull();
      expect(h.state.newElement).toBeNull();
      expect(h.state.activeTool.type).toBe("selection");
      expect(h.elements.filter((el) => !el.isDeleted).length).toBe(0);
    });

    it("pressing Escape during delayed alt-drag duplication cancels duplication cleanly", async () => {
      const { container } = await render(
        <Excalidraw handleKeyboardGlobally={true} />,
      );
      const canvas = container.querySelector("canvas.interactive")!;

      const rect = await API.createElement({
        type: "rectangle",
        x: 20,
        y: 20,
        width: 80,
        height: 80,
      });
      API.setElements([rect]);
      API.setSelectedElements([rect]);

      const selDeferred = createDeferred<string>();
      const dupDeferred = createDeferred<string>();
      let calls = 0;
      setElementIdAllocator(() => {
        calls += 1;
        return calls === 1 ? selDeferred.promise : dupDeferred.promise;
      });

      fireEvent.pointerDown(canvas, { clientX: 50, clientY: 50 });
      await act(async () => {
        selDeferred.resolve("sel-escape-1");
        await h.app.waitForPendingOperations();
      });

      fireEvent.pointerMove(canvas, {
        clientX: 80,
        clientY: 80,
        altKey: true,
      });
      fireEvent.keyDown(document, { key: KEYS.ESCAPE });
      fireEvent.pointerUp(canvas, { clientX: 100, clientY: 100 });

      await act(async () => {
        dupDeferred.resolve("cancelled-dup-1");
        await h.app.waitForPendingOperations();
      });

      expect(h.elements.length).toBe(1);
      expect(h.state.selectedElementsAreBeingDragged).toBe(false);
      expect(h.state.cursorButton).toBe("up");
    });

    it("switching tools via toolbar while pointerDown allocation is pending aborts old tool creation", async () => {
      const { container } = await render(
        <Excalidraw handleKeyboardGlobally={true} />,
      );
      const canvas = container.querySelector("canvas.interactive")!;

      const deferred = createDeferred<string>();
      setElementIdAllocator(() => deferred.promise);

      UI.clickTool("rectangle");
      fireEvent.pointerDown(canvas, { clientX: 30, clientY: 20 });
      fireEvent.pointerMove(canvas, { clientX: 80, clientY: 80 });
      UI.clickTool("ellipse");
      fireEvent.pointerUp(canvas, { clientX: 80, clientY: 80 });

      await act(async () => {
        deferred.resolve("aborted-rect-on-tool-switch");
        await h.app.waitForPendingOperations();
      });

      expect(h.elements.length).toBe(0);
      expect(h.state.activeTool.type).toBe("ellipse");
      expect(h.state.newElement).toBeNull();
    });

    it("ignores keyboard tool shortcut mid-drag while pointerDown allocation is pending (matches sync behavior)", async () => {
      const { container } = await render(
        <Excalidraw handleKeyboardGlobally={true} />,
      );
      const canvas = container.querySelector("canvas.interactive")!;

      const deferred = createDeferred<string>();
      setElementIdAllocator(() => deferred.promise);

      UI.clickTool("rectangle");
      fireEvent.pointerDown(canvas, { clientX: 30, clientY: 20 });
      fireEvent.pointerMove(canvas, { clientX: 80, clientY: 80 });
      fireEvent.keyDown(document, { key: "o" });
      expect(h.state.activeTool.type).toBe("rectangle");
      fireEvent.pointerUp(canvas, { clientX: 80, clientY: 80 });

      await act(async () => {
        deferred.resolve("rect-kept-on-key-shortcut");
        await h.app.waitForPendingOperations();
      });

      expect(h.elements.length).toBe(1);
      expect(h.elements[0].id).toBe("rect-kept-on-key-shortcut");
      expect(h.elements[0].type).toBe("rectangle");
      expect(h.elements[0].width).toBe(50);
      expect(h.elements[0].height).toBe(60);
      expect(h.state.activeTool.type).toBe("selection");
    });

    it("switching tools AFTER pointerUp preserves the completed stroke and keeps the newly selected tool", async () => {
      const { container } = await render(
        <Excalidraw handleKeyboardGlobally={true} />,
      );
      const canvas = container.querySelector("canvas.interactive")!;

      const deferred = createDeferred<string>();
      setElementIdAllocator(() => deferred.promise);

      UI.clickTool("rectangle");
      fireEvent.pointerDown(canvas, { clientX: 10, clientY: 10 });
      fireEvent.pointerMove(canvas, { clientX: 60, clientY: 50 });
      fireEvent.pointerUp(canvas, { clientX: 60, clientY: 50 });

      // User immediately switches to ellipse before rectangle's ID arrives
      UI.clickTool("ellipse");

      await act(async () => {
        deferred.resolve("completed-rect-before-switch");
        await h.app.waitForPendingOperations();
      });

      expect(h.elements.length).toBe(1);
      expect(h.elements[0].id).toBe("completed-rect-before-switch");
      expect(h.elements[0].type).toBe("rectangle");
      expect(h.elements[0].width).toBe(50);
      expect(h.elements[0].height).toBe(40);
      // Newly selected tool must NOT be clobbered back to selection
      expect(h.state.activeTool.type).toBe("ellipse");
    });

    it("preserves multiple rapid freedraw strokes started while previous allocations are still pending", async () => {
      const { container } = await render(
        <Excalidraw handleKeyboardGlobally={true} />,
      );
      const canvas = container.querySelector("canvas.interactive")!;

      const deferred1 = createDeferred<string>();
      const deferred2 = createDeferred<string>();
      let calls = 0;
      setElementIdAllocator(() => {
        calls += 1;
        return calls === 1 ? deferred1.promise : deferred2.promise;
      });

      UI.clickTool("freedraw");

      // Stroke 1 completes before ID #1 resolves
      fireEvent.pointerDown(canvas, { clientX: 10, clientY: 10 });
      fireEvent.pointerMove(canvas, { clientX: 30, clientY: 30 });
      fireEvent.pointerUp(canvas, { clientX: 30, clientY: 30 });

      // Stroke 2 starts and completes before ID #1 resolves
      fireEvent.pointerDown(canvas, { clientX: 100, clientY: 100 });
      fireEvent.pointerMove(canvas, { clientX: 140, clientY: 150 });
      fireEvent.pointerUp(canvas, { clientX: 140, clientY: 150 });

      await act(async () => {
        deferred1.resolve("freedraw-stroke-1");
        await Promise.resolve();
        deferred2.resolve("freedraw-stroke-2");
        await h.app.waitForPendingOperations();
      });

      expect(h.elements.length).toBe(2);
      const [s1, s2] = h.elements as ExcalidrawFreeDrawElement[];
      expect(s1.id).toBe("freedraw-stroke-1");
      expect(s1.x).toBe(10);
      expect(s1.y).toBe(10);
      expect(s1.points.length).toBeGreaterThanOrEqual(2);

      expect(s2.id).toBe("freedraw-stroke-2");
      expect(s2.x).toBe(100);
      expect(s2.y).toBe(100);
      expect(s2.points.length).toBeGreaterThanOrEqual(2);
    });

    it("preserves both shapes when drawing rectangle, switching to ellipse, and drawing ellipse before IDs resolve", async () => {
      const { container } = await render(
        <Excalidraw handleKeyboardGlobally={true} />,
      );
      const canvas = container.querySelector("canvas.interactive")!;

      const deferred1 = createDeferred<string>();
      const deferred2 = createDeferred<string>();
      let calls = 0;
      setElementIdAllocator(() => {
        calls += 1;
        return calls === 1 ? deferred1.promise : deferred2.promise;
      });

      UI.clickTool("rectangle");
      fireEvent.pointerDown(canvas, { clientX: 10, clientY: 10 });
      fireEvent.pointerMove(canvas, { clientX: 50, clientY: 50 });
      fireEvent.pointerUp(canvas, { clientX: 50, clientY: 50 });

      UI.clickTool("ellipse");
      fireEvent.pointerDown(canvas, { clientX: 100, clientY: 100 });
      fireEvent.pointerMove(canvas, { clientX: 170, clientY: 150 });
      fireEvent.pointerUp(canvas, { clientX: 170, clientY: 150 });

      await act(async () => {
        deferred1.resolve("rapid-rect-1");
        await Promise.resolve();
        deferred2.resolve("rapid-ellipse-2");
        await h.app.waitForPendingOperations();
      });

      expect(h.elements.length).toBe(2);
      expect(h.elements[0]).toEqual(
        expect.objectContaining({
          id: "rapid-rect-1",
          type: "rectangle",
          x: 10,
          y: 10,
          width: 40,
          height: 40,
        }),
      );
      expect(h.elements[1]).toEqual(
        expect.objectContaining({
          id: "rapid-ellipse-2",
          type: "ellipse",
          x: 100,
          y: 100,
          width: 70,
          height: 50,
        }),
      );
      expect(h.state.activeTool.type).toBe("selection");
    });

    it("preserves rapid multi-point arrow clicks and Enter finalization while initial ID allocation is pending", async () => {
      const { container } = await render(
        <Excalidraw handleKeyboardGlobally={true} />,
      );
      const canvas = container.querySelector("canvas.interactive")!;

      const deferred = createDeferred<string>();
      setElementIdAllocator(() => deferred.promise);

      UI.clickTool("arrow");

      // Click 1
      fireEvent.pointerDown(canvas, { clientX: 30, clientY: 30 });
      fireEvent.pointerUp(canvas, { clientX: 30, clientY: 30 });

      // Move + Click 2
      fireEvent.pointerMove(canvas, { clientX: 80, clientY: 60 });
      fireEvent.pointerDown(canvas, { clientX: 80, clientY: 60 });
      fireEvent.pointerUp(canvas, { clientX: 80, clientY: 60 });

      // Move + Click 3 + Enter to finalize
      fireEvent.pointerMove(canvas, { clientX: 130, clientY: 120 });
      fireEvent.pointerDown(canvas, { clientX: 130, clientY: 120 });
      fireEvent.pointerUp(canvas, { clientX: 130, clientY: 120 });
      fireEvent.keyDown(document, { key: KEYS.ENTER });

      await act(async () => {
        deferred.resolve("rapid-multipoint-arrow");
        await h.app.waitForPendingOperations();
      });

      expect(h.elements.length).toBe(1);
      const arrow = h.elements[0] as ExcalidrawLinearElement;
      expect(arrow.id).toBe("rapid-multipoint-arrow");
      expect(arrow.type).toBe("arrow");
      expect(arrow.x).toBe(30);
      expect(arrow.y).toBe(30);
      expect(arrow.points).toEqual([
        [0, 0],
        [50, 30],
        [100, 90],
      ]);
      expect(h.state.multiElement).toBeNull();
    });

    it("replays modifier keydown (Shift) queued during pending allocation so aspect-ratio lock is not lost", async () => {
      const { container } = await render(
        <Excalidraw handleKeyboardGlobally={true} />,
      );
      const canvas = container.querySelector("canvas.interactive")!;

      const deferred = createDeferred<string>();
      setElementIdAllocator(() => deferred.promise);

      UI.clickTool("rectangle");
      fireEvent.pointerDown(canvas, { clientX: 30, clientY: 20 });
      fireEvent.pointerMove(canvas, { clientX: 100, clientY: 60 });
      // User presses Shift while holding pointer still, before ID resolves
      fireEvent.keyDown(window, { key: "Shift", shiftKey: true });
      fireEvent.pointerUp(canvas, { clientX: 100, clientY: 60, shiftKey: true });

      await act(async () => {
        deferred.resolve("shift-square-rect");
        await h.app.waitForPendingOperations();
      });

      expect(h.elements.length).toBe(1);
      expect(h.elements[0].id).toBe("shift-square-rect");
      expect(h.elements[0].width).toBe(70);
      expect(h.elements[0].height).toBe(70);
    });

    it("hands off a still-active second gesture cleanly when the first gesture finishes resolving", async () => {
      const { container } = await render(
        <Excalidraw handleKeyboardGlobally={true} />,
      );
      const canvas = container.querySelector("canvas.interactive")!;

      const deferred1 = createDeferred<string>();
      const deferred2 = createDeferred<string>();
      let calls = 0;
      setElementIdAllocator(() => {
        calls += 1;
        return calls === 1 ? deferred1.promise : deferred2.promise;
      });

      UI.clickTool("freedraw");

      // Stroke 1 finishes before ID #1 resolves
      fireEvent.pointerDown(canvas, { clientX: 10, clientY: 10 });
      fireEvent.pointerMove(canvas, { clientX: 30, clientY: 30 });
      fireEvent.pointerUp(canvas, { clientX: 30, clientY: 30 });

      // Stroke 2 starts and moves, but pointer is STILL DOWN when ID #1 resolves
      fireEvent.pointerDown(canvas, { clientX: 100, clientY: 100 });
      fireEvent.pointerMove(canvas, { clientX: 120, clientY: 130 });

      await act(async () => {
        deferred1.resolve("handoff-stroke-1");
        await Promise.resolve();
        await Promise.resolve();
      });

      // Continue moving and release Stroke 2 after handoff
      fireEvent.pointerMove(canvas, { clientX: 160, clientY: 180 });
      fireEvent.pointerUp(canvas, { clientX: 160, clientY: 180 });

      await act(async () => {
        deferred2.resolve("handoff-stroke-2");
        await h.app.waitForPendingOperations();
      });

      expect(h.elements.length).toBe(2);
      const [s1, s2] = h.elements as ExcalidrawFreeDrawElement[];
      expect(s1.id).toBe("handoff-stroke-1");
      expect(s2.id).toBe("handoff-stroke-2");
      expect(s2.points.length).toBeGreaterThanOrEqual(3);
      expect(h.state.newElement).toBeNull();
    });

    it("still drains a queued second gesture if the first gesture's ID allocation fails", async () => {
      const consoleErrorSpy = vi
        .spyOn(console, "error")
        .mockImplementation(() => {});

      const { container } = await render(
        <Excalidraw handleKeyboardGlobally={true} />,
      );
      const canvas = container.querySelector("canvas.interactive")!;

      const deferred1 = createDeferred<string>();
      const deferred2 = createDeferred<string>();
      let calls = 0;
      setElementIdAllocator(() => {
        calls += 1;
        return calls === 1 ? deferred1.promise : deferred2.promise;
      });

      UI.clickTool("freedraw");

      fireEvent.pointerDown(canvas, { clientX: 10, clientY: 10 });
      fireEvent.pointerMove(canvas, { clientX: 30, clientY: 30 });
      fireEvent.pointerUp(canvas, { clientX: 30, clientY: 30 });

      fireEvent.pointerDown(canvas, { clientX: 100, clientY: 100 });
      fireEvent.pointerMove(canvas, { clientX: 140, clientY: 150 });
      fireEvent.pointerUp(canvas, { clientX: 140, clientY: 150 });

      await act(async () => {
        deferred1.reject(new Error("Transient allocation error"));
        await Promise.resolve();
        deferred2.resolve("recovered-stroke-2");
        await h.app.waitForPendingOperations();
      });

      expect(consoleErrorSpy).toHaveBeenCalled();
      expect(h.elements.length).toBe(1);
      expect(h.elements[0].id).toBe("recovered-stroke-2");
      expect(h.elements[0].x).toBe(100);
      expect(h.elements[0].y).toBe(100);
    });
  });

  describe("non-pointer & collaboration concurrency during pending ID allocation", () => {
    it("preserves remote collaborator updates arriving while actionDuplicateSelection is pending", async () => {
      await render(<Excalidraw isCollaborating={true} />);
      const rectA = await API.createElement({
        type: "rectangle",
        id: "rect-a",
        x: 10,
        y: 10,
        width: 50,
        height: 50,
        backgroundColor: "transparent",
      });
      const remoteRect = await API.createElement({
        type: "rectangle",
        id: "remote-rect",
        x: 200,
        y: 200,
        width: 60,
        height: 60,
      });
      API.setElements([rectA]);
      API.setSelectedElements([rectA]);

      const deferred = createDeferred<string>();
      setElementIdAllocator(() => deferred.promise);

      // Kick off async duplication (do not await yet)
      const dupPromise = h.app.actionManager.executeAction(
        actionDuplicateSelection,
      );

      // Remote collaborator edits rectA and adds remoteRect while ID allocation is pending
      const updatedRectA = newElementWith(rectA, { backgroundColor: "#e03131" });
      API.updateScene({
        elements: [updatedRectA, remoteRect],
        captureUpdate: CaptureUpdateAction.NEVER,
      });

      await act(async () => {
        deferred.resolve("dup-rect-a");
        await dupPromise;
        await h.app.waitForPendingOperations();
      });

      const liveIds = h.elements.filter((el) => !el.isDeleted).map((el) => el.id);
      expect(liveIds).toContain("rect-a");
      expect(liveIds).toContain("dup-rect-a");
      expect(liveIds).toContain("remote-rect");
      expect(liveIds.length).toBe(3);

      // Remote edit on rectA must NOT be reverted
      const finalRectA = h.elements.find((el) => el.id === "rect-a")!;
      expect(finalRectA.backgroundColor).toBe("#e03131");
    });

    it("preserves both duplicates when actionDuplicateSelection is triggered twice before IDs resolve", async () => {
      await render(<Excalidraw />);
      const rectA = await API.createElement({
        type: "rectangle",
        id: "rect-a",
        x: 10,
        y: 10,
        width: 50,
        height: 50,
      });
      API.setElements([rectA]);
      API.setSelectedElements([rectA]);

      const deferred1 = createDeferred<string>();
      const deferred2 = createDeferred<string>();
      let calls = 0;
      setElementIdAllocator(() => {
        calls += 1;
        return calls === 1 ? deferred1.promise : deferred2.promise;
      });

      const p1 = h.app.actionManager.executeAction(actionDuplicateSelection);
      const p2 = h.app.actionManager.executeAction(actionDuplicateSelection);

      await act(async () => {
        deferred1.resolve("dup-1");
        await p1;
        deferred2.resolve("dup-2");
        await p2;
        await h.app.waitForPendingOperations();
      });

      const ids = h.elements.filter((el) => !el.isDeleted).map((el) => el.id);
      expect(ids).toEqual(expect.arrayContaining(["rect-a", "dup-1", "dup-2"]));
      expect(ids.length).toBe(3);
    });

    it("preserves remote collaborator elements arriving during delayed alt-drag duplication", async () => {
      const { container } = await render(<Excalidraw isCollaborating={true} />);
      const canvas = container.querySelector("canvas.interactive")!;

      const rectA = await API.createElement({
        type: "rectangle",
        id: "rect-a",
        x: 20,
        y: 20,
        width: 80,
        height: 80,
      });
      const remoteRect = await API.createElement({
        type: "rectangle",
        id: "remote-during-alt-drag",
        x: 300,
        y: 300,
        width: 40,
        height: 40,
      });
      API.setElements([rectA]);
      API.setSelectedElements([rectA]);

      const selDeferred = createDeferred<string>();
      const dupDeferred = createDeferred<string>();
      let calls = 0;
      setElementIdAllocator(() => {
        calls += 1;
        return calls === 1 ? selDeferred.promise : dupDeferred.promise;
      });

      fireEvent.pointerDown(canvas, { clientX: 50, clientY: 50 });
      await act(async () => {
        selDeferred.resolve("sel-alt-collab");
        await h.app.waitForPendingOperations();
      });

      fireEvent.pointerMove(canvas, {
        clientX: 80,
        clientY: 80,
        altKey: true,
      });

      // Remote collaborator adds a new element while alt-drag duplicateElements is pending
      API.updateScene({
        elements: [...h.elements, remoteRect],
        captureUpdate: CaptureUpdateAction.NEVER,
      });

      fireEvent.pointerUp(canvas, { clientX: 100, clientY: 100 });

      await act(async () => {
        dupDeferred.resolve("alt-dup-collab");
        await h.app.waitForPendingOperations();
      });

      const ids = h.elements.filter((el) => !el.isDeleted).map((el) => el.id);
      expect(ids).toEqual(
        expect.arrayContaining([
          "rect-a",
          "alt-dup-collab",
          "remote-during-alt-drag",
        ]),
      );
      expect(ids.length).toBe(3);
    });

    it("preserves remote collaborator elements arriving while actionWrapTextInContainer is pending", async () => {
      await render(<Excalidraw isCollaborating={true} />);
      const textA = await API.createElement({
        type: "text",
        id: "text-a",
        x: 20,
        y: 20,
        text: "Hello",
      });
      const remoteRect = await API.createElement({
        type: "rectangle",
        id: "remote-during-wrap",
        x: 250,
        y: 250,
        width: 50,
        height: 50,
      });
      API.setElements([textA]);
      API.setSelectedElements([textA]);

      const deferred = createDeferred<string>();
      setElementIdAllocator(() => deferred.promise);

      const wrapPromise = h.app.actionManager.executeAction(
        actionWrapTextInContainer,
      );

      API.updateScene({
        elements: [...h.elements, remoteRect],
        captureUpdate: CaptureUpdateAction.NEVER,
      });

      await act(async () => {
        deferred.resolve("wrap-container-1");
        await wrapPromise;
        await h.app.waitForPendingOperations();
      });

      const liveIds = h.elements.filter((el) => !el.isDeleted).map((el) => el.id);
      expect(liveIds).toEqual(
        expect.arrayContaining([
          "text-a",
          "wrap-container-1",
          "remote-during-wrap",
        ]),
      );
      expect(liveIds.length).toBe(3);
    });

    it("does not insert an orphaned container when remote update deletes text during actionWrapTextInContainer", async () => {
      await render(<Excalidraw isCollaborating={true} />);
      const textA = await API.createElement({
        type: "text",
        id: "text-deleted-remotely",
        x: 20,
        y: 20,
        text: "Gone",
      });
      API.setElements([textA]);
      API.setSelectedElements([textA]);

      const deferred = createDeferred<string>();
      setElementIdAllocator(() => deferred.promise);

      const wrapPromise = h.app.actionManager.executeAction(
        actionWrapTextInContainer,
      );

      API.updateScene({
        elements: [newElementWith(textA, { isDeleted: true })],
        captureUpdate: CaptureUpdateAction.NEVER,
      });

      await act(async () => {
        deferred.resolve("orphan-container");
        await wrapPromise;
        await h.app.waitForPendingOperations();
      });

      expect(h.elements.filter((el) => !el.isDeleted).length).toBe(0);
    });

    it("does not insert an orphaned frame when remote update deletes selection during actionWrapSelectionInFrame", async () => {
      await render(<Excalidraw isCollaborating={true} />);
      const rectA = await API.createElement({
        type: "rectangle",
        id: "rect-deleted-remotely",
        x: 20,
        y: 20,
        width: 80,
        height: 80,
      });
      API.setElements([rectA]);
      API.setSelectedElements([rectA]);

      const deferred = createDeferred<string>();
      setElementIdAllocator(() => deferred.promise);

      const framePromise = h.app.actionManager.executeAction(
        actionWrapSelectionInFrame,
      );

      API.updateScene({
        elements: [newElementWith(rectA, { isDeleted: true })],
        captureUpdate: CaptureUpdateAction.NEVER,
      });

      await act(async () => {
        deferred.resolve("orphan-frame");
        await framePromise;
        await h.app.waitForPendingOperations();
      });

      expect(h.elements.filter((el) => !el.isDeleted).length).toBe(0);
    });

    it("preserves remote collaborator updates arriving while pointerDown drag-create is pending", async () => {
      const { container } = await render(<Excalidraw isCollaborating={true} />);
      const canvas = container.querySelector("canvas.interactive")!;

      const remoteRect = await API.createElement({
        type: "rectangle",
        id: "remote-during-draw",
        x: 200,
        y: 200,
        width: 60,
        height: 60,
      });

      const deferred = createDeferred<string>();
      setElementIdAllocator(() => deferred.promise);

      UI.clickTool("rectangle");
      fireEvent.pointerDown(canvas, { clientX: 20, clientY: 20 });
      fireEvent.pointerMove(canvas, { clientX: 80, clientY: 70 });

      API.updateScene({
        elements: [remoteRect],
        captureUpdate: CaptureUpdateAction.NEVER,
      });

      fireEvent.pointerUp(canvas, { clientX: 80, clientY: 70 });

      await act(async () => {
        deferred.resolve("local-drawn-rect");
        await h.app.waitForPendingOperations();
      });

      const liveIds = h.elements.filter((el) => !el.isDeleted).map((el) => el.id);
      expect(liveIds).toEqual(
        expect.arrayContaining(["remote-during-draw", "local-drawn-rect"]),
      );
      const localRect = h.elements.find((el) => el.id === "local-drawn-rect")!;
      expect(localRect.width).toBe(60);
      expect(localRect.height).toBe(50);
    });

    it("aborts bound text creation if remote update deletes container while startTextEditing is pending", async () => {
      const { container } = await render(<Excalidraw isCollaborating={true} />);
      const canvas = container.querySelector("canvas.interactive")!;

      const rectA = await API.createElement({
        type: "rectangle",
        id: "container-deleted-remotely",
        x: 20,
        y: 20,
        width: 100,
        height: 100,
      });
      API.setElements([rectA]);

      const deferred = createDeferred<string>();
      setElementIdAllocator(() => deferred.promise);

      fireEvent.doubleClick(canvas, { clientX: 70, clientY: 70 });

      API.updateScene({
        elements: [newElementWith(rectA, { isDeleted: true })],
        captureUpdate: CaptureUpdateAction.NEVER,
      });

      await act(async () => {
        deferred.resolve("orphan-bound-text");
        await h.app.waitForPendingOperations();
      });

      expect(h.elements.filter((el) => !el.isDeleted).length).toBe(0);
      expect(h.state.editingTextElement).toBeNull();
      expect(document.querySelector(".excalidraw-wysiwyg")).toBeNull();
    });

    it("blocks Undo mid-drag while pointerDown allocation is pending (matches sync behavior)", async () => {
      const { container } = await render(
        <Excalidraw handleKeyboardGlobally={true} />,
      );
      const canvas = container.querySelector("canvas.interactive")!;

      const rect1 = await UI.createElement("rectangle", {
        x: 10,
        y: 10,
        width: 40,
        height: 40,
      });
      expect(h.elements.filter((el) => !el.isDeleted).length).toBe(1);

      const deferred = createDeferred<string>();
      setElementIdAllocator(() => deferred.promise);

      UI.clickTool("rectangle");
      fireEvent.pointerDown(canvas, { clientX: 100, clientY: 100 });
      fireEvent.pointerMove(canvas, { clientX: 160, clientY: 150 });
      // Ctrl+Z mid-drag should NOT undo rect1
      fireEvent.keyDown(document, { key: "z", ctrlKey: true });
      fireEvent.pointerUp(canvas, { clientX: 160, clientY: 150 });

      await act(async () => {
        deferred.resolve("rect-2-after-blocked-undo");
        await h.app.waitForPendingOperations();
      });

      const liveIds = h.elements.filter((el) => !el.isDeleted).map((el) => el.id);
      expect(liveIds).toEqual(
        expect.arrayContaining([rect1.id, "rect-2-after-blocked-undo"]),
      );
      expect(liveIds.length).toBe(2);
    });

    it("queues Undo pressed immediately after pointerUp so it undoes the just-drawn element", async () => {
      const { container } = await render(
        <Excalidraw handleKeyboardGlobally={true} />,
      );
      const canvas = container.querySelector("canvas.interactive")!;

      const rect1 = await UI.createElement("rectangle", {
        x: 10,
        y: 10,
        width: 40,
        height: 40,
      });

      const deferred = createDeferred<string>();
      setElementIdAllocator(() => deferred.promise);

      UI.clickTool("rectangle");
      fireEvent.pointerDown(canvas, { clientX: 100, clientY: 100 });
      fireEvent.pointerMove(canvas, { clientX: 160, clientY: 150 });
      fireEvent.pointerUp(canvas, { clientX: 160, clientY: 150 });
      // User immediately presses Ctrl+Z before rect2's ID resolves
      fireEvent.keyDown(document, { key: "z", ctrlKey: true });

      await act(async () => {
        deferred.resolve("rect-2-to-undo");
        await h.app.waitForPendingOperations();
      });

      const liveIds = h.elements.filter((el) => !el.isDeleted).map((el) => el.id);
      expect(liveIds).toEqual([rect1.id]);
    });

    it("queues Delete pressed immediately after pointerUp so it deletes the just-drawn element", async () => {
      const { container } = await render(
        <Excalidraw handleKeyboardGlobally={true} />,
      );
      const canvas = container.querySelector("canvas.interactive")!;

      const deferred = createDeferred<string>();
      setElementIdAllocator(() => deferred.promise);

      UI.clickTool("rectangle");
      fireEvent.pointerDown(canvas, { clientX: 20, clientY: 20 });
      fireEvent.pointerMove(canvas, { clientX: 90, clientY: 80 });
      fireEvent.pointerUp(canvas, { clientX: 90, clientY: 80 });
      fireEvent.keyDown(document, { key: KEYS.DELETE });

      await act(async () => {
        deferred.resolve("rect-to-delete");
        await h.app.waitForPendingOperations();
      });

      expect(h.elements.filter((el) => !el.isDeleted).length).toBe(0);
    });

    it("discards stale pointer and action allocations when resetScene is called before IDs resolve", async () => {
      const { container } = await render(<Excalidraw />);
      const canvas = container.querySelector("canvas.interactive")!;

      const rectA = await API.createElement({
        type: "rectangle",
        id: "pre-reset-rect",
        x: 10,
        y: 10,
        width: 50,
        height: 50,
      });
      API.setElements([rectA]);
      API.setSelectedElements([rectA]);

      const dupDeferred = createDeferred<string>();
      const drawDeferred = createDeferred<string>();
      let calls = 0;
      setElementIdAllocator(() => {
        calls += 1;
        return calls === 1 ? dupDeferred.promise : drawDeferred.promise;
      });

      const dupPromise = h.app.actionManager.executeAction(
        actionDuplicateSelection,
      );
      UI.clickTool("rectangle");
      fireEvent.pointerDown(canvas, { clientX: 30, clientY: 30 });
      fireEvent.pointerMove(canvas, { clientX: 90, clientY: 90 });
      fireEvent.pointerUp(canvas, { clientX: 90, clientY: 90 });

      act(() => {
        h.app.api.resetScene();
      });

      await act(async () => {
        dupDeferred.resolve("stale-dup-after-reset");
        drawDeferred.resolve("stale-draw-after-reset");
        await dupPromise;
        await h.app.waitForPendingOperations();
      });

      expect(h.elements.length).toBe(0);
      expect(h.state.newElement).toBeNull();
    });
  });
});
