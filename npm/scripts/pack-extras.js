// Copies LICENSE, NOTICE and README.md from the repository root into npm/
// for `npm pack` and `npm publish` (prepack), and removes them afterwards
// (postpack). It refuses to pack when one of them is already in npm/, so a
// file that is not a copy made here is never overwritten or deleted.
"use strict";

const fs = require("fs");
const path = require("path");

const FILES = ["LICENSE", "NOTICE", "README.md"];
const pkgDir = path.resolve(__dirname, "..");
const rootDir = path.resolve(pkgDir, "..");

function copy() {
    const present = FILES.filter((name) => fs.existsSync(path.join(pkgDir, name)));
    if (present.length > 0) {
        console.error(
            `pack-extras: ${present.map((name) => `npm/${name}`).join(", ")} already exists. ` +
            "Packing copies these from the repository root, so move or delete the file in npm/ first."
        );
        process.exit(1);
    }
    for (const name of FILES) {
        fs.copyFileSync(path.join(rootDir, name), path.join(pkgDir, name));
    }
}

function clean() {
    // postpack runs only after a prepack that found none of these files, so
    // every file removed here is a copy that copy() made.
    for (const name of FILES) {
        fs.rmSync(path.join(pkgDir, name), { force: true });
    }
}

const mode = process.argv[2];
if (mode === "copy") {
    copy();
} else if (mode === "clean") {
    clean();
} else {
    console.error("usage: node scripts/pack-extras.js copy|clean");
    process.exit(2);
}
