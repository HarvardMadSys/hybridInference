import { mkdir, mkdtemp, rm, symlink, truncate, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';

import { NextRequest } from 'next/server';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { GET } from '@/app/site-assets/[[...path]]/route';

import { deploymentDefaultAssets, MAX_SITE_ASSET_BYTES } from './site-assets';

const SVG = '<svg xmlns="http://www.w3.org/2000/svg"><path d="M0 0"/></svg>';

describe('deploymentDefaultAssets', () => {
  let temporaryDirectory: string;
  let assetsDirectory: string;

  beforeEach(async () => {
    temporaryDirectory = await mkdtemp(path.join(tmpdir(), 'hybrid-default-assets-'));
    assetsDirectory = path.join(temporaryDirectory, 'public-assets');
    await mkdir(assetsDirectory);
    vi.stubEnv('SITE_ASSETS_DIR', assetsDirectory);
  });

  afterEach(async () => {
    vi.unstubAllEnvs();
    await rm(temporaryDirectory, { recursive: true, force: true });
  });

  it('finds nothing in an empty directory', async () => {
    await expect(deploymentDefaultAssets()).resolves.toEqual({ logoUrl: '', faviconUrl: '' });
  });

  it.each(['', 'relative/site-assets'])(
    'looks nowhere when SITE_ASSETS_DIR is %j',
    async (configured) => {
      await writeFile(path.join(assetsDirectory, 'logo.svg'), SVG);
      vi.stubEnv('SITE_ASSETS_DIR', configured);

      await expect(deploymentDefaultAssets()).resolves.toEqual({ logoUrl: '', faviconUrl: '' });
    },
  );

  it('takes the first conventional file of each kind', async () => {
    await writeFile(path.join(assetsDirectory, 'logo.svg'), SVG);
    await writeFile(path.join(assetsDirectory, 'logo.png'), Buffer.from([1]));
    await writeFile(path.join(assetsDirectory, 'favicon.ico'), Buffer.from([0, 0, 1, 0]));
    await writeFile(path.join(assetsDirectory, 'favicon.png'), Buffer.from([1]));

    await expect(deploymentDefaultAssets()).resolves.toEqual({
      logoUrl: '/site-assets/logo.svg',
      faviconUrl: '/site-assets/favicon.ico',
    });
  });

  it('falls through to a later name when an earlier one is missing', async () => {
    await writeFile(path.join(assetsDirectory, 'logo.webp'), Buffer.from([1]));

    await expect(deploymentDefaultAssets()).resolves.toEqual({
      logoUrl: '/site-assets/logo.webp',
      faviconUrl: '',
    });
  });

  it('follows a symlink to a file inside the directory', async () => {
    await mkdir(path.join(assetsDirectory, 'brand'));
    await writeFile(path.join(assetsDirectory, 'brand', 'icon.svg'), SVG);
    await symlink(path.join('brand', 'icon.svg'), path.join(assetsDirectory, 'favicon.svg'));

    await expect(deploymentDefaultAssets()).resolves.toMatchObject({
      faviconUrl: '/site-assets/favicon.svg',
    });
  });

  it('ignores what /site-assets would refuse to serve', async () => {
    // A directory, a link out of the directory, a link to a file of another
    // type, and a file over the size limit.
    await mkdir(path.join(assetsDirectory, 'logo.svg'));
    const outside = path.join(temporaryDirectory, 'outside.png');
    await writeFile(outside, Buffer.from([1]));
    await symlink(outside, path.join(assetsDirectory, 'logo.png'));
    await writeFile(path.join(assetsDirectory, 'notes.txt'), 'not an image');
    await symlink('notes.txt', path.join(assetsDirectory, 'logo.webp'));
    await writeFile(path.join(assetsDirectory, 'favicon.svg'), '');
    await truncate(path.join(assetsDirectory, 'favicon.svg'), MAX_SITE_ASSET_BYTES + 1);

    await expect(deploymentDefaultAssets()).resolves.toEqual({ logoUrl: '', faviconUrl: '' });
  });

  it('only picks URLs that /site-assets serves', async () => {
    await writeFile(path.join(assetsDirectory, 'logo.png'), Buffer.from([1, 2, 3]));
    await writeFile(path.join(assetsDirectory, 'favicon.svg'), SVG);

    const { logoUrl, faviconUrl } = await deploymentDefaultAssets();

    for (const url of [logoUrl, faviconUrl]) {
      const response = await GET(new NextRequest(`https://console.example.test${url}`));
      expect(response.status).toBe(200);
    }
  });
});
