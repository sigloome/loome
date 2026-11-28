# Frontend: code conventions and component format

Updated and checked: 2026-10-12; on 2026-10-16, original chapters 4-5 were merged per the clause-count limit, clause text unchanged. Applies to frontend code review, issued as one review document; for the entry and the pre-CR checks see the [frontend review standard](index.md). Example comments are translated to English per the added requirement that code comments be in English.

Source: a team frontend review doc (the original citation is recorded in the project configuration); the page showed a last-edited date of 2025-10-22.

## 4 Code conventions

### 4.1 Naming conventions

| Object | Rule | Example |
|---|---|---|
| Variables and functions | camelCase | `maxValue`, `getUserInfo` |
| Components | PascalCase | `UserInfo`, `MyComponent` |
| Constants | All caps with underscores | `MAX_VALUE` |

### 4.2 Code style

- Use ESLint and Prettier to keep code consistent and avoid style differences.
- Prefer template strings to reduce string concatenation.
- Use self-closing tags, for example `<MyComponent />`, instead of writing paired closing tags.

### 4.3 Comment conventions

- Write detailed JSDoc for functions and components, describing the function, parameters and return value.
- Add comments to complex algorithms or logic, explaining how they work.
- Supplementary requirement: the above comments and all other code comments use English; see [Code comments in English](../standards.md#code-comments-in-english).

## 5 Component format style suggestions

The original suggests organizing components in the following order; grouping image and style imports is a non-mandatory suggestion:

1. Imports: organize regular modules, images and styles separately.
2. Type definitions: Props, enums, etc.; callback Props start with `on`.
3. Constants.
4. Component description: name, function, notes; for shared components or components provided for others to use, the types must be written in the comment.
5. Inside the component: state, refs, other Hook return values and immutable constants; ref variable names should preferably carry a `Ref` suffix.
6. Lifecycle area.
7. Function area: listening, requests, data transformation, calculation, updates, etc. Transformation and calculation functions should be pure, reading external variables as little as possible; `handle`-style callbacks go lower down, near the JSX where possible.
8. Values derived from state or other values needed for rendering.
9. The JSX return structure.

The example below keeps the original example's sections, naming illustration and placeholder logic, translates the Chinese comments to English, and fixes layout issues such as comment terminators. The example shows layout; it omits project-specific dependencies and business implementation and is not a complete component that can run as-is.

````tsx
/** Group image and style imports separately (optional). */
import React, { useEffect, useRef, useState } from 'react';
import { genBlock } from '@/utils';
// ...
import img_xxxxx from '@/assets/images/xxxx.xx';
// ...
import './style.less';

/******* Type definitions *******/
interface XxxYxxProps {
  value?: number;
  /** Callback names should start with "on". */
  onChange?: () => void;
}

enum XxxXxxType {
  SomeType1 = 0,
  SomeType2 = 1,
}
// ...

/******* Constants *******/
const XXX_XXX = [];

/**
 * XxxYxx component.
 * @desc Describe the component and any usage considerations.
 * Include types in comments for shared components or components used by others.
 * ```ts
 * interface XxxYxxProps {
 *   value?: number;
 *   onChange?: () => void;
 * }
 * ```
 */
export const XxxYxx: React.FC<XxxYxxProps> = () => {
  /******* State, refs, other Hook results, and immutable constants *******/
  const navigation = useNavigation();
  /** Prefer the "Ref" suffix for ref variables. */
  const xxxRef = useRef();
  const [count, setCount] = useState<number>(0);

  /******* Lifecycle *******/
  useEffect(() => {}, []);
  useEffect(() => {}, [count]);
  // ...

  /******* Functions *******/
  const listenXxxx = () => {};
  const fetchXxxx = () => {};
  // Keep transformation and calculation functions pure; avoid external variables.
  const formatXxxx = () => {};
  const calcXxxx = () => {};
  // ...
  const updateXxxx = () => {};
  // Keep event handlers near the JSX at the bottom.
  const handleXxxx = () => {};

  /******* Derived state and other values used during rendering *******/
  const xxx = count + 1;

  return (
    <div className={block()}>
      {xxxx}
      ...
    </div>
  );
};
````
