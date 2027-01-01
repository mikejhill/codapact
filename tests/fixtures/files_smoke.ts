// Exercises a generated TypeScript client that downloads a file: node smoke.ts <index.ts> <baseUrl>
const { Client } = await import(process.argv[2]);
const client = new Client({ baseUrl: process.argv[3] });
const photo: Uint8Array = await client.getPhoto();
console.log(JSON.stringify({ photo: [...photo], note: await client.getNote() }));
