export default async function handler(req, res) {
  const { url } = req.query;

  if (!url) {
    return res.status(400).json({ error: 'Missing url parameter' });
  }

  try {
    const parsedUrl = new URL(url);
    // Basic security check: only allow http/https protocols
    if (!['http:', 'https:'].includes(parsedUrl.protocol)) {
      return res.status(400).json({ error: 'Invalid protocol' });
    }

    const response = await fetch(parsedUrl.toString(), {
      headers: {
        // Helps prevent blocks from sites like arXiv or academic repositories
        'User-Agent': 'Mozilla/5.0 (compatible; DocumentDownloader/1.0)',
      },
    });

    if (!response.ok) {
      return res
        .status(response.status)
        .json({ error: `Upstream server responded with ${response.status}` });
    }

    const contentType = response.headers.get('content-type') || 'application/pdf';
    const arrayBuffer = await response.arrayBuffer();
    const buffer = Buffer.from(arrayBuffer);

    // Force browser to treat response as a downloadable file
    res.setHeader('Content-Type', contentType);
    res.setHeader('Content-Disposition', 'attachment');
    res.setHeader('Cache-Control', 's-maxage=3600, stale-while-revalidate');

    return res.status(200).send(buffer);
  } catch (error) {
    console.error('Proxy download error:', error);
    return res.status(500).json({ error: 'Failed to fetch the document' });
  }
}
