#!/usr/bin/env node
import{fileURLToPath as o}from"node:url";import r from"node:path";import{runEntry as m}from"../src/update.mjs";await m(r.resolve(r.dirname(o(import.meta.url)),".."));
