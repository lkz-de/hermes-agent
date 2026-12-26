// node --test reporter: "FAILED <file>::<test>" per failed test, then why. The shape Nightkeep reads.
import path from "node:path";

export default async function* reporter(source) {
    let passed = 0;
    for await (const { type, data } of source) {
        if (type === "test:pass" && data.details?.type !== "suite") {
            passed++;
        } else if (type === "test:fail" && data.details?.type !== "suite") {
            const file = path.relative(process.cwd(), data.file ?? "");
            const error = data.details.error;
            yield `FAILED ${file}::${data.name}\n${error?.cause?.stack ?? error?.cause ?? error?.stack ?? error}\n\n`;
        } else if (type === "test:stderr" || type === "test:stdout") {
            yield data.message;
        }
    }
    yield `${passed} passed\n`;
}
