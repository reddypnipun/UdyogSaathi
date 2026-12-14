import { test } from "node:test";
import assert from "node:assert/strict";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { HostedAvailabilityNotice } from "./availability.ts";

test("hosted notice explains both unavailable features without implying local restrictions", () => {
  const markup = renderToStaticMarkup(createElement(HostedAvailabilityNotice));
  assert.match(markup, /role="note"/);
  assert.match(markup, /Voice transcription/);
  assert.match(markup, /live market-price lookup/);
  assert.match(markup, /currently unavailable in the hosted service/);
});
