import { randomId } from "@excalidraw/common";

export type ElementIdAllocator = () => Promise<string>;

const defaultIdAllocator: ElementIdAllocator = async () => randomId();

let currentIdAllocator: ElementIdAllocator = defaultIdAllocator;

export const allocateElementId = async (): Promise<string> => {
  return currentIdAllocator();
};

export const setElementIdAllocator = (
  allocator: ElementIdAllocator | null,
): void => {
  currentIdAllocator = allocator ?? defaultIdAllocator;
};
